"""Current user's repository catalog for session creation and binding."""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ai_coding_harness.api.routes.command_environment import (
    CredentialInputRoute,
    audit_change,
    require_cipher,
)
from ai_coding_harness.api.session_lookup import current_user_id
from ai_coding_harness.db.dao.command_environment import EnvironmentScope, save_variable
from ai_coding_harness.db.dao.session_repositories import ensure_repository_identity
from ai_coding_harness.db.models import CommandEnvironmentVariable, RegisteredRepository
from ai_coding_harness.server.interrupts.schema import InitialEnvironmentVariable
from ai_coding_harness.tools.repo_access import repository_spec

router = APIRouter(prefix="/me/repositories", tags=["repository-catalog"], route_class=CredentialInputRoute)


class RepositoryRegistration(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    display_name: str = Field(default="", max_length=120)
    environment: list[InitialEnvironmentVariable] = Field(default_factory=list, max_length=50)


class RepositoryName(BaseModel):
    display_name: str = Field(min_length=1, max_length=120)


class RepositoryItem(BaseModel):
    repository_id: int
    url: str
    display_name: str
    environment_count: int = 0

    model_config = {"from_attributes": True}


def _owner(request: Request) -> int:
    user_id = current_user_id(request)
    if user_id is None:
        raise HTTPException(401, "请先登录。")
    return user_id


async def registered_urls(request: Request, repository_ids: list[int]) -> list[str]:
    user_id = _owner(request)
    async with request.app.state.database.session() as db:
        rows = await db.execute(select(RegisteredRepository.repository_id, RegisteredRepository.url).where(
            RegisteredRepository.user_id == user_id,
            RegisteredRepository.repository_id.in_(repository_ids),
        ))
        urls = {repository_id: url for repository_id, url in rows}
    if any(repository_id not in urls for repository_id in repository_ids):
        raise HTTPException(404, "仓库未登记或不可用，请从设置中的仓库列表选择。")
    if len(urls) != len(repository_ids):
        raise HTTPException(422, "同一会话不能重复选择同一个仓库。")
    return [urls[repository_id] for repository_id in repository_ids]


@router.get("", response_model=list[RepositoryItem])
async def list_repositories(request: Request) -> list[RepositoryItem]:
    user_id = _owner(request)
    async with request.app.state.database.session() as db:
        variables = CommandEnvironmentVariable
        count = select(func.count()).where(
            variables.user_id == RegisteredRepository.user_id,
            variables.repository_id == RegisteredRepository.repository_id,
        ).correlate(RegisteredRepository).scalar_subquery()
        rows = await db.execute(select(RegisteredRepository, count).where(
            RegisteredRepository.user_id == user_id,
        ).order_by(RegisteredRepository.display_name, RegisteredRepository.repository_id))
        return [RepositoryItem.model_validate(row).model_copy(update={"environment_count": total})
                for row, total in rows]


@router.post("", response_model=RepositoryItem, status_code=201)
async def register_repository(body: RepositoryRegistration, request: Request) -> RepositoryItem:
    user_id = _owner(request)
    try:
        spec = repository_spec(request.app.state.settings, body.url.strip())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    names = {item.name for item in body.environment}
    if len(names) != len(body.environment):
        raise HTTPException(422, "环境变量名称不能重复。")
    cipher = require_cipher(request) if body.environment else None
    try:
        async with request.app.state.database.session() as db:
            repository_id = await ensure_repository_identity(
                db, platform=spec.platform.value, owner=spec.owner, name=spec.repo,
            )
            row = RegisteredRepository(
                user_id=user_id, repository_id=repository_id, url=spec.web_url,
                display_name=body.display_name.strip() or spec.repo,
            )
            db.add(row)
            await db.flush()
            scope = EnvironmentScope(user_id=user_id, repository_id=repository_id)
            if cipher is not None:
                for item in body.environment:
                    await save_variable(db, scope, cipher=cipher, name=item.name,
                                        value=item.value.get_secret_value(), description=item.description.strip())
            result = RepositoryItem.model_validate(row).model_copy(update={"environment_count": len(names)})
    except IntegrityError:
        raise HTTPException(409, "该仓库已登记。") from None
    for name in names:
        audit_change("save", scope, name)
    return result


@router.patch("/{repository_id}", response_model=RepositoryItem)
async def rename_repository(repository_id: int, body: RepositoryName, request: Request) -> RepositoryItem:
    user_id = _owner(request)
    name = body.display_name.strip()
    if not name:
        raise HTTPException(422, "请输入仓库名称。")
    async with request.app.state.database.session() as db:
        row = await db.get(RegisteredRepository, (user_id, repository_id), with_for_update=True)
        if row is None:
            raise HTTPException(404, "仓库未登记或不可用。")
        row.display_name = name
        total = await db.scalar(select(func.count()).select_from(CommandEnvironmentVariable).where(
            CommandEnvironmentVariable.user_id == user_id,
            CommandEnvironmentVariable.repository_id == repository_id,
        ))
        return RepositoryItem.model_validate(row).model_copy(update={"environment_count": total})
