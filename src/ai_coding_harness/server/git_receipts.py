"""Read Git facts from the bound checkout. Never replay a write to repair a receipt."""

import base64
import re
import shlex
from dataclasses import replace
from datetime import timedelta
from pathlib import PurePosixPath

from ai_coding_harness.db import dao
from ai_coding_harness.server.task_git import TaskGit

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _sha(value):
    if not _SHA.fullmatch(value):
        raise ValueError("无法核验 Git 提交。")
    return value


async def reconcile_git(database, turn, *, remote=False, expected_commit=None):
    """Serialize observations and updates for a task repository, including late receipts."""
    workspace = turn.workspace
    task = workspace.task
    session = turn.session
    binding = session.get_repository(task.session_repo_id)
    path = PurePosixPath(task.repo_dir)
    if (not path.is_absolute() or ".." in path.parts or task.session_id != session.db_id
            or path.parts[-3:] != ("tasks", str(task.task_id), str(binding.repository_id))):
        raise ValueError("任务工作区不匹配。")

    async def run(command):
        result = await workspace.sandbox.run(
            "set -eu\n" + command, cwd=task.repo_dir, timeout=timedelta(seconds=30),
        )
        if result.exit_code != 0 or getattr(result, "truncated", False):
            raise ValueError("无法核验任务仓库。")
        return result.stdout.rstrip("\r\n")

    async with database.session() as db:
        row = await dao.get_task_repository(
            db, session=session, session_repo_id=task.session_repo_id, task_id=task.task_id, lock=True,
        )
        if (not row or not row.prepared or row.task.status != "active" or row.task.plan_id != task.plan_id
                or row.identity.id != binding.repository_id or not row.branch or not row.base_ref
                or (row.branch, row.base_ref) != (task.branch, task.base_ref)):
            raise ValueError("任务或仓库绑定已变化。")
        base = _sha(row.base_commit)
        guard = TaskGit(task.repo_dir, task.task_id, binding.repository_id, row.branch,
                        session.for_repository(binding.id).repo.web_url, base, task.pr_number is not None)
        check = guard.command() + "git rev-parse --verify HEAD"
        head = _sha(await run(check))
        if expected_commit is not None and (head != expected_commit or row.latest_commit_sha != expected_commit):
            raise ValueError(f"候选提交 {expected_commit} 与工作区 {head} 或最新任务提交 {row.latest_commit_sha} 不一致。")
        tracking_ref = shlex.quote("refs/remotes/origin/" + row.branch)
        history = await run(f"""git merge-base --is-ancestor {base} {head}
git rev-parse --verify --quiet {tracking_ref} || echo missing
git rev-list --reverse --first-parent {base}..{head}
echo END""")
        tracking, *values, end = history.splitlines()
        if end != "END":
            raise ValueError("提交清单不完整。")
        # A tracking ref is only a hint that a previous push receipt may need
        # repair. Never use it as evidence without contacting the actual origin.
        remote = remote or (tracking != "missing" and tracking != row.latest_head_sha)
        commits = [_sha(value) for value in values]
        if (commits[-1] if commits else base) != head:
            raise ValueError("提交历史不完整。")
        existing = await dao.submissions_for(db, task.task_id, task.session_repo_id)
        known = {item.commit_sha for item in existing}
        # The mirror's head_sha can move on any platform poll. Only the verified
        # source watermark may exclude incoming commits from Coding receipts.
        if row.pull_request_id:
            synced = _sha(row.pull.synced_head_sha or "")
            local = await run(f"""git rev-list --reverse --first-parent {base}..{head} --not {synced}
echo END""")
            *lines, marker = local.splitlines()
            if marker != "END":
                raise ValueError("无法核验 PR 提交归属。")
            candidates = known | {_sha(value) for value in lines}
            commits = [sha for sha in commits if sha in candidates]
        for sha in commits:
            if sha in known:
                continue
            # Preserve whitespace and non-ASCII paths through line-oriented sandbox transports.
            raw = await run(f"""git show --no-patch --format=%s {sha}
bash -o pipefail -c 'git diff-tree --no-commit-id --name-only -r -z {sha}^1 {sha} | base64'
echo END""")
            subject, data = raw.split("\n", 1)
            if not data.endswith("END"):
                raise ValueError("提交信息不完整。")
            paths = base64.b64decode("".join(data[:-3].split()), validate=True)
            if paths and not paths.endswith(b"\0"):
                raise ValueError("文件清单不完整。")
            await dao.append_task_submission(
                db, session=session, task_id=task.task_id, session_repo_id=task.session_repo_id,
                plan_id=task.plan_id, commit_sha=sha, branch=task.branch, base_ref=task.base_ref,
                head_sha="", summary=subject or sha, changed_files=paths.decode().split("\0")[:-1],
            )
        submissions = await dao.submissions_for(db, task.task_id, task.session_repo_id)
        if remote:
            ref = "refs/heads/" + row.branch
            try:
                output = await run(f"git ls-remote --refs origin {shlex.quote(ref)}")
            except (ValueError, OSError, TimeoutError, RuntimeError) as exc:
                raise ValueError(f"远端分支 {row.branch} 查询失败，当前提交 {head}。") from exc
            tip = ""
            if output:
                value, name = output.split("\t")
                if name != ref:
                    raise ValueError("远端分支不匹配。")
                tip = _sha(value)
            row.latest_head_sha = tip
            for item in submissions:
                if item.commit_sha == tip:
                    item.head_sha = tip
        if await run(check) != head or turn.workspace is not workspace:
            raise ValueError("核验时工作区已变化。")
        row.latest_commit_sha = commits[-1] if commits else ""
        await db.flush()
        payload = dao.task_repository_payload(row, submissions)
    if turn.workspace is workspace:
        if task.operation == "repair":
            task = replace(task, progress_sha=head)
        turn.bind_workspace(session, workspace.with_task(task, payload))
    return payload
