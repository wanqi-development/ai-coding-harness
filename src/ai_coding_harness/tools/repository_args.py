"""Unambiguous selection for tools that address one session repository."""

from pydantic import BaseModel, Field


class RepositoryArgs(BaseModel):
    session_repo_id: int | None = Field(
        default=None, gt=0, strict=True,
        description="会话仓库绑定编号，多仓时指定。只有一个可用仓库时可省略。",
    )
