"""Pause a command for scoped input and resume using only an encrypted KV reference."""

import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from langgraph.prebuilt import ToolRuntime
from langgraph.types import interrupt
from sqlalchemy import func, or_, select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao import git_approvals
from ai_coding_harness.db.dao.work_tasks import ACTIVE_TASK_STATUSES
from ai_coding_harness.db.models import PullRequest, RepositoryIdentity, WorkTask
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.tools.context import get_configurable

logger = logging.getLogger(__name__)


class CredentialInputError(ValueError):
    """A safe, user-facing reason the command did not start."""


def credential_submission_matches(details: dict, names: set[str]) -> bool:
    requested = set(details["missing_env"])
    hints = details.get("env_hints", {})
    required = {name for name in requested if hints.get(name, {}).get("optional") is not True}
    return required <= names <= requested


async def active_credential_task(db, *, user_id: int, session_id: int, repository_id: int, task_id: int) -> bool:
    task = WorkTask
    repo = RepositoryIdentity
    found = await db.scalar(select(task.id).join(
        repo, (repo.platform == task.git_platform) & (repo.owner_key == func.lower(task.owner))
        & (repo.name_key == func.lower(task.repo)),
    ).outerjoin(PullRequest, PullRequest.id == task.pull_request_id).where(
        repo.id == repository_id, task.id == task_id, task.user_id == user_id,
        task.session_id == session_id, task.status.in_(ACTIVE_TASK_STATUSES),
        or_(PullRequest.state.is_(None), PullRequest.state.not_in(("closed", "merged"))),
    ))
    return found is not None


async def request_command_variables(
    *, database: Database, settings: Settings, store: TemporaryCredentials, runtime: ToolRuntime,
    session_id: int, user_id: int, repository_id: int, names: tuple[str, ...], configured_names: set[str],
    env_hints: dict[str, dict[str, str | bool]],
) -> tuple[dict[str, str], str | None]:
    """Return requested temporary values and a submission key for post-command cleanup."""
    turn = get_configurable("turn_state")
    task_id = getattr(turn, "work_task_id", None)
    expired_by_repo = getattr(turn, "expired_credential_names", None)
    expired_names = expired_by_repo.setdefault(str(repository_id), []) if expired_by_repo is not None else []
    task_key = None
    if type(task_id) is int:
        async with database.session() as db:
            active = await active_credential_task(
                db, user_id=user_id, session_id=session_id, repository_id=repository_id, task_id=task_id,
            )
        key = store.task_key(user_id, session_id, repository_id, task_id)
        if active:
            task_key = key
        else:
            await store.discard(key)

    try:
        task_values = (await store.read(task_key) or {}) if task_key else {}
    except Exception:
        raise CredentialInputError("暂时无法读取任务环境变量，请稍后重试。命令未执行。") from None
    available = {name: task_values[name] for name in names if name in task_values}
    execution_id = getattr(runtime.execution_info, "task_id", None) or ""
    attempt = ""
    while True:
        # A replay must revisit its original interrupt even if values changed while it was paused.
        request_hash = sha256(f"command-env:{execution_id}:{runtime.tool_call_id}:{attempt}".encode()).hexdigest()
        missing = [name for name in names if name not in configured_names and name not in available]
        async with database.session() as db:
            approval = await git_approvals.get_approval_by_hash(db, session_id=session_id, request_hash=request_hash)
            if approval is None:
                if not missing:
                    return available, None
                if any(name in expired_names for name in missing):
                    raise CredentialInputError(
                        f"本轮已停止等待凭证，缺少 {'、'.join(missing)}，命令未执行。请继续可完成的步骤，"
                        "若无法推进则结束本轮并向用户说明。"
                    )
                missing_hints = {name: env_hints[name] for name in missing if env_hints.get(name)}
                approval = await git_approvals.create_or_get_approval(
                    db, session_id=session_id, request_hash=request_hash, tool_call_id=runtime.tool_call_id,
                    command="", action=git_approvals.COMMAND_ENV_ACTION, risk="credential_input",
                    options=[{"id": "deny", "label": "取消输入"}],
                    details={
                        "missing_env": missing, "task_available": task_key is not None,
                        **({"env_hints": missing_hints} if missing_hints else {}),
                        "_user_id": user_id, "_repository_id": repository_id, "_task_id": task_id if task_key else None,
                    },
                    expires_at=datetime.now(UTC) + timedelta(seconds=settings.command_credential_request_seconds),
                )
        if approval.details.get("_user_id") != user_id or approval.details.get("_repository_id") != repository_id:
            raise CredentialInputError("凭证申请的仓库或所属用户已变化，命令未执行。")
        approval_id = approval.id
        decision = interrupt({"kind": git_approvals.COMMAND_ENV_ACTION, "approval_id": approval_id})
        if not isinstance(decision, dict) or decision.get("approval_id") != approval_id:
            raise CredentialInputError("凭证申请与当前命令不匹配，命令未执行。")
        submission_key = store.submission_key(approval_id)
        if decision.get("choice") != "provide" or decision.get("credential_ref") != approval_id:
            await store.discard(submission_key)
            if decision.get("choice") == "expired":
                names_waited = approval.details["missing_env"]
                expired_names.extend(name for name in names_waited if name not in expired_names)
                raise CredentialInputError(
                    f"等待凭证 {'、'.join(names_waited)} 超时，命令未执行。请继续可完成的步骤，"
                    "若无法推进则结束本轮并向用户说明。"
                )
            raise CredentialInputError("用户已跳过本次命令，命令未执行。")

        # Check the durable claim before touching Redis. A restarted worker must not
        # execute a command whose outcome might already have reached the sandbox.
        if approval.status == "consumed":
            await store.discard(submission_key)
            raise CredentialInputError("这条命令的执行已领取，请核对结果后再决定是否重试。")
        try:
            submitted = await store.read(submission_key)
        except Exception:
            raise CredentialInputError("暂时无法读取命令凭证，请稍后重试。命令未执行。") from None
        if submitted is None:
            # Replay walks the same sequence if a task pauses again after KV expiration.
            attempt = approval_id
            continue
        values = submitted["values"]
        if not credential_submission_matches(approval.details, set(values)):
            raise CredentialInputError("凭证引用与当前申请不匹配，命令未执行。")
        if any(
            name not in available and name not in configured_names and name not in values
            and env_hints.get(name, {}).get("optional") is not True
            for name in names
        ):
            # Another value originally resolved for this command may have expired
            # during the pause. Open a fresh request for the now-missing names.
            await store.discard(submission_key)
            attempt = approval_id
            continue
        if submitted["mode"] == "task":
            if task_key is None or approval.details.get("_task_id") != task_id:
                raise CredentialInputError("原任务已变更，任务凭证未使用，命令未执行。")
            try:
                if values:
                    await store.update_task(task_key, values)
            except Exception:
                raise CredentialInputError("暂时无法保存任务凭证，命令未执行。") from None
        async with database.session() as db:
            claimed = await git_approvals.consume_approval(db, session_id=session_id, approval_id=approval_id)
        if not claimed:
            raise CredentialInputError("凭证申请已被处理，命令未重复执行。")
        return {**available, **values}, submission_key


async def discard_task_credentials(store: TemporaryCredentials, database: Database, task: WorkTask) -> None:
    if task.user_id is None or task.session_id is None:
        return
    try:
        async with database.session() as db:
            repository_id = await db.scalar(select(RepositoryIdentity.id).where(
                RepositoryIdentity.platform == task.git_platform,
                RepositoryIdentity.owner_key == task.owner.lower(),
                RepositoryIdentity.name_key == task.repo.lower(),
            ))
    except Exception:
        logger.warning("无法定位待清理的任务凭证，等待 Redis TTL 回收：task_id=%s", task.id)
        return
    if repository_id is not None:
        await store.discard(store.task_key(task.user_id, task.session_id, repository_id, task.id))
