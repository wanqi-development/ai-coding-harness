"""One-shot system recovery. The model supplies identifiers, never a ref or command."""

import hashlib
import re
import shlex
from datetime import UTC, datetime, timedelta

from langgraph.types import interrupt

from ai_coding_harness.core.interrupts import InterruptKind
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import has_repository_access
from ai_coding_harness.safety.git_approval import APPROVAL_OPTIONS
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.task_git import TaskGit, WorkspaceMismatch
from ai_coding_harness.session.workspace import check_workspace_version
from ai_coding_harness.tools.context import get_configurable

_SWITCH = 'git switch --no-guess --no-overwrite-ignore -- "$expected"'
_PREFLIGHT = """
[ "$dirty" = no ] && [ "$pending" = no ] || fail unsafe
ref="refs/heads/$expected"
[ "$actual" != "$ref" ] || fail current
git check-ref-format "$ref" || fail target
if git symbolic-ref -q "$ref" >/dev/null; then fail target; fi
target=$(git rev-parse --verify "$ref^{commit}") || fail target
git merge-base --is-ancestor "$base" "$target" || fail baseline
git merge-base --is-ancestor "$head" "$target" || fail unique
registered=$(git worktree list --porcelain)
if printf '%s\\n' "$registered" | grep -Fx "branch $ref" >/dev/null; then fail occupied; fi
fingerprint=$(printf '%s\\0' "$actual" "$head" "$ref" "$target" "$base" "$common" "$gitdir" | git hash-object --stdin)
"""


async def _target(db, manager, session, task_id, key):
    binding = session.get_repository(key)
    row = await dao.get_task_repository(db, session=session, task_id=task_id, session_repo_id=key, lock=True)
    if (not row or not row.prepared or row.task.status not in dao.ACTIVE_TASK_STATUSES
            or row.identity.id != binding.repository_id or not await has_repository_access(db, session, binding, lock=True)):
        raise WorkspaceMismatch("原任务未准备、已结束或仓库权限已变化。")
    if row.pull_request_id and (not row.pull or row.pull.source == dao.PR_SOURCE_UNKNOWN or row.pull.state != "open"):
        raise WorkspaceMismatch("原 PR 已关闭或来源不明。")
    external = bool(row.pull and row.pull.source == dao.PR_SOURCE_EXTERNAL)
    check_workspace_version(row, None if external else binding.repository_id)
    directory = f"{manager.workspaces.task_root(task_id)}/{binding.repository_id}"
    guard = TaskGit(directory, task_id, binding.repository_id, row.branch,
                    session.for_repository(key).repo.web_url, row.base_commit, external)
    identity = (guard, row.task.plan_id, row.pull_request_id, row.base_ref)
    return guard, hashlib.sha256(repr(identity).encode()).hexdigest()


async def _inspect(guard, sandbox):
    result = await sandbox.run(
        guard.identity() + _PREFLIGHT + 'printf "%s\\n" "$fingerprint" "$actual" "$head" "$target"\n',
        timeout=timedelta(seconds=30),
    )
    guard.verify(result)
    lines = result.stdout.splitlines()
    if len(lines) != 4 or not all(re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", lines[i]) for i in (0, 2, 3)):
        raise WorkspaceMismatch("无法核验切回目标，已保留现场。")
    return lines


async def recover_branch(database, manager, turn, task_id, key, call_id):
    session, runtime = turn.base_workspace
    if not call_id or turn.task_closed or turn.task_id != task_id or not session.user_id:
        raise WorkspaceMismatch("请先打开对应的活跃任务，再单独申请切回。")
    thread = str(get_configurable("thread_id") or "")
    digest = hashlib.sha256(repr(("recover", session.db_id, task_id, key, thread, call_id)).encode()).hexdigest()
    request = {
        "session_id": session.db_id, "kind": InterruptKind.GIT_APPROVAL, "request_hash": digest, "thread_id": thread,
    }
    async with database.session() as db:
        row = await interrupts.find_request(db, **request)
        if row is None:
            guard, identity = await _target(db, manager, session, task_id, key)
    if row is None:
        async with database.workspace_execution(guard.directory, shared=True):
            fingerprint, actual, head, target = await _inspect(guard, runtime.sandbox)
        branch = actual.removeprefix("refs/heads/")
        async with database.session() as db:
            row = await interrupts.create_request(
                db, **request, tool_call_id=call_id, action="recoverTaskBranch", risk="branch_recovery",
                command=_SWITCH.replace('"$expected"', shlex.quote(guard.branch)),
                options=APPROVAL_OPTIONS, expires_at=datetime.now(UTC) + timedelta(minutes=10),
                details={
                    "reason": f"任务 {task_id} 仓库 {key} 工作区干净，确认从 {branch} 切回 {guard.branch}？",
                    "branch": branch, "head_sha": head, "targets": [guard.branch], "target_sha": target,
                    "_identity": identity, "_fingerprint": fingerprint,
                },
            )
    response = interrupt(interrupts.graph_payload(row))
    if (not isinstance(response, dict) or response.get("approval_id") != row.id
            or response.get("choice") != "allow" or interrupts.decision_for(row) != "allow"):
        raise WorkspaceMismatch("未确认切回，已保留现场。")
    details = interrupts.details_for(row)
    directory = f"{manager.workspaces.task_root(task_id)}/{session.get_repository(key).repository_id}"
    async with (
        database.workspace_execution(directory, shared=False),
        database.checkout_session(task_id, key) as db,
    ):
        async with db.begin():
            guard, identity = await _target(db, manager, session, task_id, key)
            if identity != details["_identity"] or not await interrupts.consume_decision(db, row=row, decision="allow"):
                raise WorkspaceMismatch("任务身份已变化或审批失效，未切换分支。")
        fingerprint = shlex.quote(details["_fingerprint"])
        script = guard.identity() + _PREFLIGHT + f"""
[ "$fingerprint" = {fingerprint} ] || fail changed
{_SWITCH} || fail unsafe
[ "$(git rev-parse HEAD)" = "$target" ] || fail changed
"""
        turn.resources.pop((task_id, key), None)
        result = await runtime.sandbox.run(script, timeout=timedelta(seconds=30), allow_replay=False)
        guard.verify(result)
        await guard.check(runtime.sandbox)
    return guard.branch
