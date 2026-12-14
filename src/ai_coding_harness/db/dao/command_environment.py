"""Database storage and encryption for command environment configuration."""

from dataclasses import dataclass
from datetime import UTC, datetime
from os import urandom

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import and_, case, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.config import Settings
from ai_coding_harness.db.models import AgentSession, CommandEnvironmentVariable, SessionRepository


class EnvironmentKeyUnavailable(ValueError):
    """The deployment has no usable environment encryption key."""


@dataclass(frozen=True)
class EnvironmentScope:
    user_id: int
    session_id: int | None = None
    repository_id: int | None = None
    session_repository_id: int | None = None

    def associated_data(self, name: str) -> bytes:
        if self.session_repository_id is not None:
            return f"command-env:binding:v1:{self.user_id}:{self.session_id}:{self.session_repository_id}:{name}".encode()
        return f"command-env:v1:{self.user_id}:{self.session_id}:{self.repository_id}:{name}".encode()


def environment_cipher(settings: Settings) -> AESGCM:
    try:
        key = bytes.fromhex(settings.command_env_encryption_key.get_secret_value())
    except ValueError:
        raise EnvironmentKeyUnavailable from None
    if len(key) != 32:
        raise EnvironmentKeyUnavailable
    return AESGCM(key)


def _scope_filter(scope: EnvironmentScope):
    row = CommandEnvironmentVariable
    return (row.user_id == scope.user_id, row.session_id == scope.session_id,
            row.repository_id == scope.repository_id, row.session_repository_id == scope.session_repository_id)


async def list_variables(db: AsyncSession, scope: EnvironmentScope) -> list[CommandEnvironmentVariable]:
    result = await db.scalars(
        select(CommandEnvironmentVariable).where(*_scope_filter(scope)).order_by(CommandEnvironmentVariable.name)
    )
    return list(result)


async def save_variable(
    db: AsyncSession, scope: EnvironmentScope, *, cipher: AESGCM, name: str, value: str, description: str,
) -> CommandEnvironmentVariable:
    nonce = urandom(12)
    ciphertext = nonce + cipher.encrypt(nonce, value.encode(), scope.associated_data(name))
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    changes = {"description": description, "ciphertext": ciphertext, "updated_at": datetime.now(UTC)}
    row = CommandEnvironmentVariable
    conflict_filter = None
    if scope.session_repository_id is not None:
        keys = ["session_repository_id", "name"]
    elif scope.session_id is not None:
        keys = ["session_id", "name"]
        conflict_filter = row.session_repository_id.is_(None)
    else:
        keys = ["user_id", "repository_id", "name"]
    statement = insert(CommandEnvironmentVariable).values(
        user_id=scope.user_id, session_id=scope.session_id, repository_id=scope.repository_id,
        session_repository_id=scope.session_repository_id, name=name, **changes,
    ).on_conflict_do_update(index_elements=keys, index_where=conflict_filter, set_=changes).returning(CommandEnvironmentVariable)
    result = await db.scalars(statement)
    return result.one()


async def delete_variable(db: AsyncSession, scope: EnvironmentScope, name: str) -> bool:
    result = await db.execute(delete(CommandEnvironmentVariable).where(
        *_scope_filter(scope), CommandEnvironmentVariable.name == name,
    ).returning(CommandEnvironmentVariable.id))
    return result.scalar_one_or_none() is not None


async def command_variables(
    db: AsyncSession, *, user_id: int, session_id: int, session_repo_id: int | None, names: tuple[str, ...],
) -> tuple[int, dict[str, tuple[EnvironmentScope, bytes]]] | None:
    """Validate the workspace binding and fetch only requested, winning values."""
    binding = SessionRepository
    result = await db.execute(
        select(binding.id, binding.repository_id).join(AgentSession, AgentSession.id == binding.session_id).where(
            binding.session_id == session_id,
            AgentSession.user_id == user_id, AgentSession.status == "active",
            *((binding.id == session_repo_id,) if session_repo_id is not None else ()),
        ).limit(2)
    )
    rows = result.all()
    bound = rows[0] if len(rows) == 1 else None
    if bound is None:
        return None
    binding_id, repository_id = bound
    if not names:
        return repository_id, {}

    row = CommandEnvironmentVariable
    records = await db.execute(select(row.name, row.session_id, row.repository_id, row.session_repository_id, row.ciphertext).where(
        row.user_id == user_id, row.name.in_(names),
        or_(
            row.repository_id == repository_id,
            and_(row.session_id == session_id,
                 or_(row.session_repository_id.is_(None), row.session_repository_id == binding_id)),
        ),
    ).order_by(case((row.session_repository_id.is_not(None), 2), (row.session_id.is_not(None), 1), else_=0)))
    # Higher-priority values replace earlier defaults with the same name.
    values = {
        name: (
            EnvironmentScope(
                user_id=user_id, session_id=stored_session_id,
                repository_id=stored_repository_id, session_repository_id=stored_binding_id,
            ),
            ciphertext,
        )
        for name, stored_session_id, stored_repository_id, stored_binding_id, ciphertext in records
    }
    return repository_id, values
