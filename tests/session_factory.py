"""A single bound repository for unit tests without a database."""

from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.user_runtime import UserRuntimeSettings


def single_repo_session(public_id: str, db_id: int, repo: RepoSpec, *, credential_version: int = 0, **kwargs) -> Session:
    session = Session(public_id, db_id, **kwargs)
    session.set_repositories((RepositoryBinding(
        1, 1, repo.web_url, repo.platform.value, repo.owner.lower(), repo.repo.lower(),
    ),))
    github = repo.platform == Platform.GITHUB
    session.runtime_settings = UserRuntimeSettings(
        credential_version=credential_version,
        user_id=session.user_id or 0, repo_view_dir="", repo_view_dir_source="default",
        gitee_base_branch="master", github_base_branch="main", agent_models={},
        github_access_token=repo.token if github else "", github_username=repo.git_username if github else "",
        gitee_access_token="" if github else repo.token, gitee_username="" if github else repo.git_username,
    )
    return session.for_repository(1)
