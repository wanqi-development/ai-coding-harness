"""Create persistent snapshots and approval rows for dangerous Git commands."""

from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from deepagents.backends.protocol import BackendProtocol

from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import GitApproval
from ai_coding_harness.safety.git_policy import GitPolicyDecision
from ai_coding_harness.tools.context import get_configurable

APPROVAL_OPTIONS: list[dict[str, Any]] = [
    {
        "id": "deny",
        "label": "拒绝执行，让 Agent 换一种做法",
        "description": "不执行命令，把拒绝结果返回给主控模型。",
        "tone": "safe",
    },
    {
        "id": "allow",
        "label": "允许本次执行",
        "description": "只允许这一条命令执行一次。",
        "tone": "danger",
    },
    {
        "id": "terminate",
        "label": "终止本轮",
        "description": "不执行命令，结束当前运行并保留已产生内容。",
        "tone": "neutral",
    },
]


@dataclass(frozen=True)
class GitApprovalContext:
    database: Database
    session_id: int
    repo_dir: str
    backend: BackendProtocol


async def _exec(backend: BackendProtocol, command: str) -> tuple[str, int]:
    execute = getattr(backend, "aexecute", None)
    if not callable(execute):
        raise TypeError("当前后端不支持命令执行")
    response = await execute(command, timeout=30)
    output = str(getattr(response, "output", "") or "").strip()
    code = getattr(response, "exit_code", None)
    return output, int(code if code is not None else 0)


async def _snapshot(
    ctx: GitApprovalContext,
    *,
    command: str,
    risk: str,
) -> dict[str, Any]:
    repo = shlex.quote(ctx.repo_dir.rstrip("/"))
    clean_preview = ""
    if risk == "delete_untracked":
        clean_preview, code = await _exec(
            ctx.backend,
            f"git -C {repo} clean -ndx",
        )
        if code != 0:
            raise ValueError("无法生成 git clean dry-run 清单")
    script = f"""set -eu
repo={repo}
cd "$repo"
recovery_dir=$(git rev-parse --git-path harness-recovery)
mkdir -p "$recovery_dir"
stamp=$(date -u +%Y%m%dT%H%M%SZ)-$$
git status --porcelain=v2 > "$recovery_dir/$stamp.status"
git diff --binary > "$recovery_dir/$stamp.unstaged.patch"
git diff --cached --binary > "$recovery_dir/$stamp.staged.patch"
git rev-parse HEAD > "$recovery_dir/$stamp.head"
git branch --show-current > "$recovery_dir/$stamp.branch"
git ls-remote --heads origin > "$recovery_dir/$stamp.remote" || true
printf '__HARNESS_GIT_APPROVAL__%s\\n' "$recovery_dir/$stamp"
"""
    output, code = await _exec(ctx.backend, script)
    if code != 0:
        raise ValueError(output[:500] or "无法保存 Git 恢复快照")
    marker = next(
        (
            line.split("__HARNESS_GIT_APPROVAL__", 1)[1].strip()
            for line in output.splitlines()
            if "__HARNESS_GIT_APPROVAL__" in line
        ),
        "",
    )
    if not marker:
        raise ValueError("恢复快照未返回落点")
    branch, code = await _exec(
        ctx.backend, f"git -C {repo} branch --show-current"
    )
    head, head_code = await _exec(ctx.backend, f"git -C {repo} rev-parse HEAD")
    if code != 0 or head_code != 0:
        raise ValueError("无法读取当前分支或 HEAD")
    status, status_code = await _exec(
        ctx.backend, f"git -C {repo} status --porcelain=v2"
    )
    if status_code != 0:
        raise ValueError("无法读取工作区状态")
    return {
        "branch": branch.splitlines()[0].strip() if branch else "",
        "head_sha": head.splitlines()[0].strip() if head else "",
        "status": status.splitlines()[:80],
        "status_truncated": max(0, len(status.splitlines()) - 80),
        "recovery_path": marker,
        "clean_preview": clean_preview.splitlines()[:80],
        "clean_preview_truncated": max(
            0, len(clean_preview.splitlines()) - 80
        ),
        "command": command,
    }


async def create_git_approval(
    ctx: GitApprovalContext,
    *,
    command: str,
    tool_call_id: str,
    thread_id: str,
    decision: GitPolicyDecision,
    ttl: timedelta = timedelta(minutes=10),
) -> GitApproval:
    request_hash = hashlib.sha256(
        repr((ctx.session_id, thread_id, tool_call_id, command)).encode()
    ).hexdigest()
    async with ctx.database.session() as db:
        existing = await dao.get_approval_by_hash(
            db, session_id=ctx.session_id, request_hash=request_hash
        )
        if existing is not None:
            return existing
    fingerprint = await workspace_fingerprint(ctx, decision.risk)
    details = await _snapshot(ctx, command=command, risk=decision.risk)
    if await workspace_fingerprint(ctx, decision.risk) != fingerprint:
        raise ValueError("生成审批快照期间 Git 工作区发生变化")
    details.update(
        reason=decision.reason,
        targets=list(decision.targets),
        preview_commands=list(decision.preview_commands),
        thread_id=thread_id,
        fingerprint=fingerprint,
        _turn=get_configurable("git_approval_turn"),
    )
    async with ctx.database.session() as db:
        row = await dao.create_or_get_approval(
            db,
            session_id=ctx.session_id,
            request_hash=request_hash,
            tool_call_id=tool_call_id,
            command=command,
            action=decision.action,
            risk=decision.risk,
            options=APPROVAL_OPTIONS,
            details=details,
            expires_at=datetime.now(UTC) + ttl,
        )
        await db.refresh(row)
        return row


def interrupt_payload(row: GitApproval) -> dict[str, Any]:
    payload = dao.approval_payload(row)
    payload["kind"] = "git_approval"
    return payload


async def workspace_fingerprint(ctx: GitApprovalContext, risk: str) -> str:
    repo = shlex.quote(ctx.repo_dir.rstrip("/"))
    preview = "git clean -ndx" if risk == "delete_untracked" else ":"
    remote = "git ls-remote --heads --tags origin" if risk in {"force_push", "remote_delete"} else ":"
    output, code = await _exec(
        ctx.backend,
        f"""set -eu
cd {repo}
head=$(git rev-parse HEAD)
branch=$(git symbolic-ref -q HEAD || :)
refs=$(git for-each-ref --format='%(refname) %(objectname)')
status=$(git status --porcelain=v2 --untracked-files=all)
unstaged=$(git diff --binary)
staged=$(git diff --cached --binary)
preview=$({preview})
remote=$({remote})
printf '%s\\0' "$head" "$branch" "$refs" "$status" "$unstaged" "$staged" "$preview" "$remote" |
    git hash-object --stdin
""",
    )
    if code != 0 or not output:
        raise ValueError("无法复核 Git 工作区状态")
    return output
