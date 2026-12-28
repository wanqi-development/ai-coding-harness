"""Reconcile an existing task with its PR source. Platform polls never advance trust."""

import re
import shlex
from dataclasses import replace
from datetime import timedelta

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.pull_requests import PR_SOURCE_EXTERNAL, PR_SOURCE_OWNED
from ai_coding_harness.db.dao.session_repositories import has_repository_access
from ai_coding_harness.db.models import PullRequest
from ai_coding_harness.server.pr_workspace import SourceMoved, check_source, pull_head
from ai_coding_harness.server.task_git import TaskGit
from ai_coding_harness.tools.pr_client import pull_state


async def _binding(db, session, task, *, lock=False):
    binding = session.get_repository(task.session_repo_id)
    if not await has_repository_access(db, session, binding):
        raise ValueError("PR 仓库权限已变化。")
    row = await dao.get_task_repository(
        db, session=session, task_id=task.task_id, session_repo_id=binding.id, lock=lock,
    )
    if (not row or row.task.status != "active" or row.identity.id != binding.repository_id
            or row.pull_request_id != task.pull_request_id or not row.pull
            or (row.branch, row.base_ref) != (task.branch, task.base_ref)):
        raise ValueError("PR 与原任务或仓库的关联已变化。")
    pull = await db.get(PullRequest, row.pull_request_id, with_for_update=lock, populate_existing=True)
    if (pull.state != "open" or pull.source not in PR_SOURCE_OWNED | {PR_SOURCE_EXTERNAL}
            or (pull.platform, pull.repo_owner.lower(), pull.repo_name.lower())
            != (binding.platform, binding.owner.lower(), binding.name.lower())
            or (pull.number if pull.source == PR_SOURCE_EXTERNAL else None) != task.pr_number):
        raise ValueError("PR 已结束或来源身份不符。")
    return row, pull


async def _lookup(tracker, pull, task, full_name):
    raw, current = await tracker.lookup(pull.number)
    branch, tip = pull_head(raw)
    head = raw.get("head") or {}
    repo = head.get("repo") if isinstance(head, dict) else None
    origin = repo.get("full_name") if isinstance(repo, dict) else None
    if (current.id != pull.id or current.state != "open" or pull_state(raw) != "open"
            or current.source != pull.source or branch != task.branch or current.head_sha != tip
            or not isinstance(origin, str) or origin.casefold() != full_name.casefold()
            or not isinstance(raw.get("base"), dict) or raw["base"].get("ref") != task.base_ref
            or branch == task.base_ref or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", tip)):
        raise ValueError("PR 已结束，或来源仓库、分支、目标分支和提交无法核验。")
    return tip


async def _initialize(sandbox, task, url, tip):
    command = f"""set -eu
dir={shlex.quote(task.repo_dir)}
[ ! -L "$dir" ] && [ ! -L "$(dirname "$dir")" ] && [ ! -L "$(dirname "$(dirname "$dir")")" ] || exit 1
[ ! -e "$dir" ] || exit 1
mkdir -p "$(dirname "$dir")"
git -c credential.helper= clone --branch {shlex.quote(task.branch)} -- {shlex.quote(url)} "$dir"
[ "$(git -C "$dir" rev-parse HEAD)" = {tip} ]
"""
    result = await sandbox.run(command, timeout=timedelta(seconds=320), allow_replay=False)
    if result.exit_code:
        raise ValueError("外部 PR 初始提交无法核验，已保留现场。")


async def sync_task_source(database, tracker, session, workspace, *, expected=None, allow_advance=True):
    task = workspace.task
    async with database.session() as db:
        row, pull = await _binding(db, session, task)
        previous = pull.synced_head_sha
        base, prepared = row.base_commit, row.prepared
    if not prepared and (not task.pr_number or expected is not None or base):
        raise ValueError("原 PR 工作区未准备，禁止自动重建。")
    if prepared and not previous:
        raise ValueError("缺少上次可信的 PR 来源提交，无法判断是否回退。")
    binding = session.get_repository(task.session_repo_id)
    url = session.repo.web_url

    async def lookup():
        tip = await _lookup(tracker, pull, task, binding.full_name)
        if expected is not None and expected != tip:
            raise ValueError("PR 来源版本已变化，原操作或审批失效，请重新核验。")
        return tip

    for attempt in range(2):
        tip = await lookup()
        if not prepared:
            await _initialize(workspace.sandbox, task, url, tip)
        guard = TaskGit(task.repo_dir, task.task_id, binding.repository_id, task.branch,
                        url, base or tip, task.pr_number is not None)
        try:
            state = await check_source(workspace.sandbox, guard, tip, previous or tip)
            if state.relation == "behind" and allow_advance:
                if await lookup() != tip:
                    raise SourceMoved("快进前 PR 来源版本已变化。")
                state = await check_source(workspace.sandbox, guard, tip, previous or tip, advance_from=state.local)
            break
        except SourceMoved:
            if attempt or expected is not None or not prepared:
                raise
    async with database.session() as db:
        current, live = await _binding(db, session, task, lock=True)
        if ((current.base_commit, current.prepared) != (base, prepared)
                or live.synced_head_sha != previous or live.head_sha != tip or live.head_ref != task.branch):
            raise ValueError("核验期间 PR 或工作区登记发生变化，请重新核验。")
        if not state.blocked and state.relation != "resolving":
            live.synced_head_sha = tip
            if not prepared:
                current.base_commit, current.prepared = tip, True
    return replace(workspace, task=replace(task, source_sha=tip), source=state)
