"""Write-only credential configuration for repository registrants and session owners."""

import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.api.session_lookup import current_user_id
from ai_coding_harness.db.dao.command_environment import (
    EnvironmentKeyUnavailable,
    EnvironmentScope,
    delete_variable,
    environment_cipher,
    list_variables,
    save_variable,
)
from ai_coding_harness.db.models import (
    AgentSession,
    RegisteredRepository,
    SessionRepository,
)
from ai_coding_harness.server.interrupts.schema import (
    EnvironmentItem,
    EnvironmentValue,
    VariableName,
)

logger = logging.getLogger(__name__)


class CredentialInputRoute(APIRoute):
    """FastAPI's default validation response can echo the submitted value."""

    validation_error_detail = "配置格式无效，请检查变量名称、值和说明。"

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def safe_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, self.validation_error_detail) from None

        return safe_handler


router = APIRouter(tags=["command-environment"], route_class=CredentialInputRoute)
REPOSITORY_ENV = "/me/repositories/{repository_id}/environment"
SESSION_ENV = "/sessions/{session_id}/environment"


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
