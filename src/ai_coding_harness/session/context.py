"""Session metadata shared by Gateway and Worker."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec, parse_repo_url
from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.session_repositories import (
    RepositoryBinding,
    has_repository_access,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import AgentSession
from ai_coding_harness.session.user_runtime import UserRuntimeSettings, load_user_runtime_settings


@dataclass
class Session:
    """会话级身份和配置，仓库按 session_repositories.id 索引。"""

    public_id: str  # 对外会话 ID（uuid）
    title: str | None = field(default=None, kw_only=True)  # 会话标题，用于显示在 UI 中
    db_id: int  # 业务库内部主键
    user_id: int | None = None
    runtime_settings: UserRuntimeSettings | None = field(default=None, repr=False)
    status: str = "active"
    request_actor_id: int | None = None
    repositories: dict[int, RepositoryBinding] = field(default_factory=dict)

    _target_id: int | None = field(default=None, repr=False, kw_only=True)

    def for_repository(self, session_repo_id: int) -> Session:
        """Return a request-local view; never change the shared session's selection."""
        binding = self.get_repository(session_repo_id)
        return replace(self, _target_id=binding.id)

    @property
    def target_binding(self) -> RepositoryBinding | None:
        if self._target_id is None:
            return None
        return self.get_repository(self._target_id)

    @property
    def repo(self) -> RepoSpec | None:
        binding = self.target_binding
        return repository_spec_for(self, binding) if binding else None

    @property
    def repo_url(self) -> str:
        binding = self.target_binding
        return binding.url if binding else ""

    def get_repository(self, session_repo_id: int | None = None) -> RepositoryBinding:
        """Resolve only an explicitly selected binding owned by this session."""
        if session_repo_id is not None and session_repo_id in self.repositories:
            return self.repositories[session_repo_id]
        if session_repo_id is None and self.repositories:
            raise ValueError("请明确指定本会话的仓库绑定 ID。")
        raise ValueError("目标仓库未绑定到本会话。")

    def set_repositories(self, bindings: tuple[RepositoryBinding, ...]) -> None:
        """Refresh bindings and clear any request-local target selection."""
        self.repositories = repository_index(bindings)
        self._target_id = None

    @classmethod
    def from_row(cls, row: AgentSession) -> Session:
        """Load stable fields. Settings and bindings are refreshed separately."""
        return cls(
            public_id=str(row.public_id), db_id=row.id, user_id=row.user_id,
            status=row.status, title=row.title,
        )


async def require_repository_access(database: Database, session: Session, binding: RepositoryBinding) -> None:
    """Authorize a request-local binding without touching a physical checkout."""
    if not session.user_id or (session.runtime_settings and session.runtime_settings.user_id != session.user_id):
        raise BindingError("SESSION_MISMATCH", "无法核验当前会话的用户身份。")
    async with database.session() as db:
        if not await has_repository_access(db, session, binding):
            raise BindingError("REPOSITORY_MISMATCH", "会话仓库身份或权限已变化。")


def git_credentials_for(session: Session, platform: Platform) -> tuple[str, str]:
    """Use the current owner's platform settings, including explicitly cleared credentials."""
    settings = session.runtime_settings
    if settings is None or settings.user_id != (session.user_id or 0):
        return "", platform.default_git_username
    if platform == Platform.GITHUB:
        return settings.github_access_token, settings.github_username or platform.default_git_username
    return settings.gitee_access_token, settings.gitee_username or platform.default_git_username


def repository_spec_for(session: Session, binding: RepositoryBinding) -> RepoSpec:
    """Build a Git target from an authorized binding without storing secrets in the index."""
    platform, owner, name = parse_repo_url(binding.url)
    if (platform.value, owner.lower(), name.lower()) != (binding.platform, binding.owner, binding.name):
        raise ValueError("仓库地址与绑定信息不一致。")
    token, username = git_credentials_for(session, platform)
    return RepoSpec(platform=platform, owner=owner, repo=name, token=token, git_username=username)


async def refresh_session_context(
    session: Session, database: Database, settings: Settings | None,
) -> None:
    """Always refresh the request-local session, even after a snapshot cache hit."""
    async with database.session() as db:
        bindings = await list_bindings(db, session.db_id)
    if settings is not None:
        session.runtime_settings = await load_user_runtime_settings(settings, database, session.user_id)
    session.set_repositories(bindings)
