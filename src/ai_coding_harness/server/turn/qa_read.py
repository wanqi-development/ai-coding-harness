"""Authorized, local-only reads. No execution binding, PR tracker or checkout preparation."""

import json
import shlex
from datetime import timedelta
from pathlib import Path

from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.pull_requests import PR_SOURCE_EXTERNAL, PR_SOURCE_OWNED
from ai_coding_harness.server.task_git import TaskGit
from ai_coding_harness.session.context import require_repository_access
from ai_coding_harness.session.workspace import check_workspace_version

_READER = Path(__file__).with_name("_task_files.py").read_text(encoding="utf-8")


async def _authorize(database, session, query):
    binding = session.get_repository(query.binding_id)
    await require_repository_access(database, session, binding)
    async with database.session() as db:
        row = await dao.get_task_repository(
            db, session=session, task_id=query.task_id, session_repo_id=binding.id,
        )
        if not row or row.identity.id != binding.repository_id or row.task.status not in {"active", "merged", "closed"}:
            raise BindingError("REPOSITORY_MISMATCH", "无法核验本会话的任务仓库。")
        if not row.prepared:
            raise BindingError("WORKSPACE_REQUIRED", "任务仓库尚未准备，只能核对登记信息，未读取代码。")
        external = False
        if row.pull_request_id is not None:
            pull = row.pull
            if (not pull or pull.source not in PR_SOURCE_OWNED | {PR_SOURCE_EXTERNAL}
                    or (pull.platform, pull.repo_owner.lower(), pull.repo_name.lower())
                    != (binding.platform, binding.owner.lower(), binding.name.lower())):
                raise ValueError("无法核验任务仓库的 PR 来源。")
            external = pull.source == PR_SOURCE_EXTERNAL
        check_workspace_version(row, None if external else binding.repository_id)
        return TaskGit(str(query.directory), row.task_id, binding.repository_id, row.branch,
                       session.for_repository(binding.id).repo.web_url, row.base_commit, external)


def _command(guard, query):
    if query.git:
        verb, *args = query.git
        fixed = {
            "diff": ["--no-ext-diff", "--no-textconv", "--ignore-submodules=all"],
            "log": ["--no-show-signature", "--no-ext-diff", "--no-textconv", "-20"],
            "status": [],
        }
        read = shlex.join(["git", "--no-pager", verb, *fixed[verb], *args, "--"])
    else:
        payload = json.dumps([query.operation, query.relative, query.options])
        read = f"python3 -I -c {shlex.quote(_READER)} <<'TASK_QUERY'\n{payload}\nTASK_QUERY"
    return (
        "export GIT_TERMINAL_PROMPT=0 GIT_NO_LAZY_FETCH=1 GIT_CONFIG_COUNT=2\n"
        "export GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=false\n"
        "export GIT_CONFIG_KEY_1=core.hooksPath GIT_CONFIG_VALUE_1=/dev/null\n"
        + guard.command()
        + r"""
[ "$(pwd -P)" = "$dir" ] || fail directory
tracked=no
untracked=no
if printf '%s\n' "$state" | grep -q '^?? '; then untracked=yes; fi
if printf '%s\n' "$state" | grep -q '^[^?]'; then tracked=yes; fi
printf 'HEAD %s | 未提交修改 %s | 未跟踪文件 %s\n' "$head" "$tracked" "$untracked"
"""
        + read + "\n"
        + r"""
[ "$(git rev-parse --verify HEAD)" = "$head" ] &&
  [ "$(git symbolic-ref --quiet HEAD)" = "$actual" ] &&
  [ "$(git status --porcelain --untracked-files=normal)" = "$state" ] || fail changed
"""
    )


async def inspect_task(database, turn, query):
    session, runtime = turn.base_workspace
    if (turn.session.user_id, turn.session.db_id) != (session.user_id, session.db_id):
        raise BindingError("SESSION_MISMATCH", "当前用户或会话已变化。")
    async with database.workspace_execution(str(query.directory), shared=True):
        guard = await _authorize(database, session, query)
        result = await runtime.sandbox.run(
            _command(guard, query), timeout=timedelta(seconds=30), allow_replay=False,
        )
        if result.exit_code == 48:
            raise ValueError("文件不存在、包含链接或无法作为普通文本读取，未返回内容。")
        guard.verify(result)
        if not result.stdout.startswith("HEAD "):
            raise ValueError("未取得任务工作区版本，已丢弃结果。")
        if guard != await _authorize(database, session, query):
            raise ValueError("读取期间任务登记已变化，已丢弃结果。")
        return f"任务 {query.task_id} | {guard.branch} | {guard.directory}\n{result.stdout}"
