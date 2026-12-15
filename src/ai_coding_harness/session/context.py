"""Session metadata shared by Gateway and Worker."""

from __future__ import annotations

from dataclasses import dataclass, field

from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec, parse_repo_url
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding, list_bindings, repository_index
from ai_coding_harness.db.models import AgentSession, Repository
from ai_coding_harness.session.user_runtime import UserRuntimeSettings, load_user_runtime_settings


@dataclass
class Session:
    """会话级身份和配置，仓库按 session_repositories.id 索引。"""

    public_id: str  # 对外会话 ID（uuid）
    db_id: int  # 业务库内部主键
    # 兼容尚未切换到 TaskContext 的调用方。
    repo: RepoSpec = field(repr=False)
    repo_url: str = field(repr=False)
    user_id: int | None = None
    runtime_settings: UserRuntimeSettings | None = field(default=None, repr=False)
    status: str = "active"
    credential_version: int = 0
    session_version: int = 0
    request_actor_id: int | None = None
    repositories: dict[int, RepositoryBinding] = field(default_factory=dict)

    def get_repository(self, session_repo_id: int | None = None) -> RepositoryBinding:
        """单仓可省略 ID，多仓须明确指定本会话的绑定 ID。"""
        if session_repo_id is None:
            if len(self.repositories) == 1:
                return next(iter(self.repositories.values()))
            if self.repositories:
                raise ValueError("会话关联多个仓库，请指定会话仓库 ID。")
        elif session_repo_id in self.repositories:
            return self.repositories[session_repo_id]
        raise ValueError("目标仓库未绑定到本会话。")

    @classmethod
    def from_rows(cls, row: AgentSession, repo: Repository) -> Session:
        """Load stable fields. Settings and bindings are refreshed separately."""
        return cls(
            public_id=str(row.public_id), db_id=row.id, user_id=row.user_id,
            repo_url=repo.url,
            repo=RepoSpec(
                platform=Platform.of(row.git_platform), owner=repo.owner, repo=repo.name,
                token=row.gitee_token or "", git_username=row.gitee_username or "",
            ),
            status=row.status,
            credential_version=int(getattr(row, "credential_version", 0) or 0),
            session_version=int(getattr(row, "session_version", 0) or 0),
        )


def git_credentials_for(session: Session, platform: Platform) -> tuple[str, str]:
    """Keep the versioned session credential, including an explicitly cleared token."""
    if platform == session.repo.platform:
        return session.repo.token, session.repo.git_username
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
        session.repositories = repository_index(await list_bindings(db, session.db_id))
    if settings is not None:
        session.runtime_settings = await load_user_runtime_settings(settings, database, session.user_id)
