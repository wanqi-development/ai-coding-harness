"""Write-only credential configuration for repository registrants and session owners."""

import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr, StringConstraints, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.api.schemas import GitApprovalInfo
from ai_coding_harness.api.session_lookup import current_user_id, resolve_session
from ai_coding_harness.db.dao import git_approvals
from ai_coding_harness.db.dao.command_environment import (
    EnvironmentKeyUnavailable,
    EnvironmentScope,
    delete_variable,
    environment_cipher,
    list_variables,
    save_variable,
)
from ai_coding_harness.db.models import AgentSession, RegisteredRepository, SessionRepository
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.server.runs import RunInProgress
from ai_coding_harness.tools.command_credentials import (
    active_credential_task,
    credential_submission_matches,
)

logger = logging.getLogger(__name__)
NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"


class CredentialInputRoute(APIRoute):
    """FastAPI's default validation response can echo the submitted value."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def safe_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "配置格式无效，请检查变量名称、值和说明。") from None

        return safe_handler


router = APIRouter(tags=["command-environment"], route_class=CredentialInputRoute)
REPOSITORY_ENV = "/me/repositories/{repository_id}/environment"
SESSION_ENV = "/sessions/{session_id}/environment"


class EnvironmentValue(BaseModel):
    value: SecretStr = Field(min_length=1, max_length=8192)
    description: str = Field(default="", max_length=500)

    @field_validator("value")
    @classmethod
    def valid_process_value(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if "\x00" in raw:
            raise ValueError("Invalid process environment value")
        try:
            raw.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Invalid process environment value") from None
        return value


class InitialEnvironmentVariable(EnvironmentValue):
    name: Annotated[str, StringConstraints(pattern=NAME_PATTERN)]


class EnvironmentItem(BaseModel):
    name: str
    description: str
    updated_at: datetime

    model_config = {"from_attributes": True}


def require_cipher(request: Request):
    try:
        return environment_cipher(request.app.state.settings)
    except EnvironmentKeyUnavailable:
        raise HTTPException(503, "环境变量加密密钥未配置或无效，请联系管理员。") from None


@asynccontextmanager
async def _owned_scope(
    request: Request, *, session_id: str | None = None, repository_id: int | None = None,
    session_repository_id: int | None = None, write: bool = False,
) -> AsyncIterator[tuple[AsyncSession, EnvironmentScope]]:
    user_id = current_user_id(request)
    if user_id is None:
        raise HTTPException(401, "请先登录。")
    async with request.app.state.database.session() as db:
        if session_id is not None:
            try:
                public_id = uuid.UUID(session_id)
            except ValueError:
                raise HTTPException(400, "会话编号无效。") from None
            query = select(AgentSession.id).where(
                AgentSession.public_id == public_id, AgentSession.user_id == user_id, AgentSession.status == "active",
            )
            db_id = await db.scalar(query.with_for_update() if write else query)
            if db_id is None:
                raise HTTPException(404, "会话不可用。")
            if session_repository_id is not None:
                binding = await db.get(SessionRepository, session_repository_id)
                if binding is None or binding.session_id != db_id:
                    raise HTTPException(404, "当前会话未绑定该仓库。")
            scope = EnvironmentScope(user_id=user_id, session_id=db_id, session_repository_id=session_repository_id)
        else:
            registration = await db.get(RegisteredRepository, (user_id, repository_id), with_for_update=write)
            if registration is None:
                raise HTTPException(404, "仓库未登记或不可用。")
            scope = EnvironmentScope(user_id=user_id, repository_id=repository_id)
        yield db, scope


def audit_change(action: str, scope: EnvironmentScope, name: str) -> None:
    logger.info(
        "命令环境配置 %s user_id=%s session_id=%s repository_id=%s session_repository_id=%s name=%s",
        action, scope.user_id, scope.session_id, scope.repository_id, scope.session_repository_id, name,
    )


async def _list(request: Request, **identifiers) -> list[EnvironmentItem]:
    async with _owned_scope(request, **identifiers) as (db, scope):
        return [EnvironmentItem.model_validate(row) for row in await list_variables(db, scope)]


async def _save(request: Request, name: str, body: EnvironmentValue, **identifiers) -> EnvironmentItem:
    async with _owned_scope(request, write=True, **identifiers) as (db, scope):
        row = await save_variable(
            db, scope, cipher=require_cipher(request), name=name,
            value=body.value.get_secret_value(), description=body.description.strip(),
        )
        result = EnvironmentItem.model_validate(row)
    audit_change("save", scope, name)
    return result


async def _delete(request: Request, name: str, **identifiers) -> Response:
    async with _owned_scope(request, write=True, **identifiers) as (db, scope):
        if not await delete_variable(db, scope, name):
            raise HTTPException(404, "环境变量不存在。")
    audit_change("delete", scope, name)
    return Response(status_code=204)


VariableName = Annotated[str, Path(pattern=NAME_PATTERN)]


@router.get(REPOSITORY_ENV)
async def repository_variables(request: Request, repository_id: int) -> list[EnvironmentItem]:
    return await _list(request, repository_id=repository_id)


@router.put(REPOSITORY_ENV + "/{name}")
async def put_repository_variable(
    request: Request, repository_id: int, name: VariableName, body: EnvironmentValue,
) -> EnvironmentItem:
    return await _save(request, name, body, repository_id=repository_id)


@router.delete(REPOSITORY_ENV + "/{name}", status_code=204)
async def delete_repository_variable(request: Request, repository_id: int, name: VariableName) -> Response:
    return await _delete(request, name, repository_id=repository_id)


@router.get(SESSION_ENV)
async def session_variables(request: Request, session_id: str, session_repository_id: int | None = None) -> list[EnvironmentItem]:
    return await _list(request, session_id=session_id, session_repository_id=session_repository_id)


@router.put(SESSION_ENV + "/{name}")
async def put_session_variable(
    request: Request, session_id: str, name: VariableName, body: EnvironmentValue,
    session_repository_id: int | None = None,
) -> EnvironmentItem:
    return await _save(request, name, body, session_id=session_id, session_repository_id=session_repository_id)


@router.delete(SESSION_ENV + "/{name}", status_code=204)
async def delete_session_variable(
    request: Request, session_id: str, name: VariableName, session_repository_id: int | None = None,
) -> Response:
    return await _delete(request, name, session_id=session_id, session_repository_id=session_repository_id)


class CredentialSubmission(BaseModel):
    mode: Literal["task", "command"]
    values: dict[str, SecretStr] = Field(max_length=32)

    @field_validator("values")
    @classmethod
    def validate_values(cls, values: dict[str, SecretStr]) -> dict[str, SecretStr]:
        for value in values.values():
            if not 1 <= len(value.get_secret_value()) <= 8192:
                raise ValueError("Invalid environment value length")
            EnvironmentValue.valid_process_value(value)
        return values


@router.post("/sessions/{session_id}/environment-requests/{approval_id}")
async def submit_credentials(
    request: Request, session_id: str, approval_id: str, body: CredentialSubmission,
) -> GitApprovalInfo:
    session = await resolve_session(request, session_id)
    user_id = current_user_id(request)
    state = request.app.state
    async with state.database.session() as db:
        row = await git_approvals.get_approval(db, session_id=session.db_id, approval_id=approval_id, lock=True)
        if (
            row is None or row.action != git_approvals.COMMAND_ENV_ACTION
            or user_id is None or row.details.get("_user_id") != user_id
        ):
            raise HTTPException(404, "凭证申请不存在。")
        if run_id := row.details.get("_credential_run_id"):
            return GitApprovalInfo(**git_approvals.approval_payload(row), run_id=run_id)
        expires_at = row.expires_at if row.expires_at.tzinfo is not None else row.expires_at.replace(tzinfo=UTC)
        if (row.status != git_approvals.PENDING or not row.details.get("_interrupt_id")
                or row.details.get("_resume_finished") or expires_at <= datetime.now(UTC)):
            raise HTTPException(410, "凭证申请已结束或超时。")
        if not credential_submission_matches(row.details, set(body.values)):
            raise HTTPException(422, "请填写本次申请的必填变量，选填项可以留空。")
        if body.mode == "task":
            task_id = row.details.get("_task_id")
            if type(task_id) is not int or not await active_credential_task(
                db, user_id=user_id, session_id=session.db_id,
                repository_id=row.details["_repository_id"], task_id=task_id,
            ):
                raise HTTPException(409, "当前没有可以保存任务级凭证的有效任务。")
        redis = getattr(state, "redis", None)
        if redis is None:
            raise HTTPException(503, "临时凭证存储暂不可用。")
        require_cipher(request)
        store = TemporaryCredentials(redis, state.settings)
        try:
            # NX preserves the original submission if Redis accepted it but the dispatch response was lost.
            await store.submit(row.id, mode=body.mode,
                               values={name: value.get_secret_value() for name, value in body.values.items()})
            run_id = await state.runs.start(
                session.public_id, session, "", approval=(row.id, f"provide:{row.id}"),
            )
        except RunInProgress:
            raise HTTPException(409, "会话仍在收尾，请稍后重新提交。") from None
        except Exception:
            logger.warning("凭证续跑提交失败 session_id=%s approval_id=%s", session.db_id, row.id)
            raise HTTPException(503, "暂时无法提交凭证续跑，请重试。") from None
        row.details = {**row.details, "_credential_run_id": run_id}
        return GitApprovalInfo(**git_approvals.approval_payload(row), run_id=run_id)
