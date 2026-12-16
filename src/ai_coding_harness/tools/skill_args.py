"""Model-facing arguments for Skill tools."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from langchain_core.tools import InjectedToolCallId
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ai_coding_harness.constants.paths import SKILL_CREATOR_IMPORTS_DIR, SKILL_MANIFEST_FILE
from ai_coding_harness.core.skill_spec import (
    SkillCase,
    SkillRole,
    file_kind,
    valid_name,
    valid_package_path,
)
from ai_coding_harness.sandbox.skill_dependencies import (
    CLI_NAME_PATTERN,
    validate_dependency_package,
)
from ai_coding_harness.server.resources import relative_path

DraftKind = Literal["package", "skill", "reference", "script", "asset", "resource"]
RoleAction = Literal["add", "remove", "replace"]
GuideSection = Literal["description", "references", "test-cases", "specification"]
DependencyAction = Literal["check", "install"]
DependencyManager = Literal["uv", "npm"]
VersionFlag = Literal["--version", "-V", "version"]
PositiveVersion = Annotated[int, Field(strict=True, gt=0)]

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")


def _skill_name(value: str) -> str:
    if not valid_name(value):
        raise ValueError("使用小写字母、数字和单个连字符组成 Skill 名称")
    return value


def _package_path(value: str) -> str:
    if not valid_package_path(value):
        raise ValueError("使用包内相对路径，避免空路径、父目录与特殊字符")
    return value


def _script_argument(value: str) -> str:
    if "\0" in value:
        raise ValueError("脚本参数不能包含 NUL 字符")
    return value


SkillName = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_skill_name)]
PackagePath = Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_package_path)]
ScriptArgument = Annotated[str, Field(max_length=2048), AfterValidator(_script_argument)]


class SkillToolArgs(BaseModel):
    """Base schema used by the Skill tool validation middleware."""

    model_config = ConfigDict(extra="forbid")


class SkillNameArgs(SkillToolArgs):
    name: SkillName = Field(description="Skill 名称，使用小写字母、数字和连字符。")


class GetSkillArgs(SkillToolArgs):
    name: SkillName | None = Field(default=None, description="Skill 名称。省略则列出已发布的技能。")
    version: PositiveVersion | None = Field(default=None, description="历史版本号。查询历史版本须提供 name。")

    @field_validator("version")
    @classmethod
    def _version_has_name(cls, value: int | None, info: ValidationInfo) -> int | None:
        if value is not None and not info.data.get("name"):
            raise ValueError("查询历史版本时需要提供 name")
        return value


class CheckoutSkillDraftArgs(SkillNameArgs):
    version: PositiveVersion | None = Field(default=None, description="来源版本号。省略则使用当前发布版本。")


class ImportSkillDraftArgs(SkillToolArgs):
    source: str = Field(description="当前会话 GitHub 下载工具返回的绝对路径。")

    @field_validator("source")
    @classmethod
    def _import_path(cls, value: str) -> str:
        prefix = f"{SKILL_CREATOR_IMPORTS_DIR}/"
        if value.startswith(prefix):
            session, _, path = value.removeprefix(prefix).partition("/")
            if valid_package_path(session) and valid_package_path(path):
                return value
        raise ValueError("使用当前会话 GitHub 下载工具返回的绝对路径")


class SaveSkillDraftArgs(SkillNameArgs):
    kind: DraftKind = Field(default="package", description="首次保存整包；修改单个文件时指定其类型。")
    path: PackagePath | None = Field(
        default=None, validate_default=True, description="文件在 Skill 包内的相对路径。kind=skill 时可省略。"
    )
    expected_revision: PositiveVersion | None = Field(
        default=None, description="更新草稿时传当前修订号。首次保存可省略。"
    )
    base_version: PositiveVersion | None = Field(
        default=None, description="基于已发布 Skill 创建草稿时，传作为来源的发布版本。"
    )

    @field_validator("path")
    @classmethod
    def _path_matches_kind(cls, path: str | None, info: ValidationInfo) -> str | None:
        kind = info.data.get("kind")
        if kind is None or kind == "package":
            return path
        effective_path = path or (SKILL_MANIFEST_FILE if kind == "skill" else None)
        if effective_path is None or file_kind(effective_path) != kind:
            raise ValueError("path 须为与 kind 匹配的包内文件路径")
        return path


class RunSkillTrialArgs(SkillNameArgs):
    cases: list[SkillCase] = Field(
        min_length=2, max_length=4, description="2–4 个试跑用例，至少包含一条应触发和一条不应触发。"
    )

    @field_validator("cases")
    @classmethod
    def _trial_cases(cls, cases: list[SkillCase]) -> list[SkillCase]:
        if {case.should_trigger for case in cases} != {True, False}:
            raise ValueError("试跑须包含应触发和不应触发的用例")
        for case in cases:
            if case.scripts and not case.should_trigger:
                raise ValueError("仅应触发的用例可以要求执行 Skill 脚本")
            for path in case.scripts:
                _package_path(path)
        return cases


class PublishSkillArgs(SkillNameArgs):
    revision: PositiveVersion = Field(description="当前已通过试跑的草稿修订号。")
    tool_call_id: Annotated[str, InjectedToolCallId]


class PublishedSkillVersionArgs(SkillNameArgs):
    expected_version: PositiveVersion = Field(description="查询得到的 Skill 当前发布版本号。")


class AssignSkillRolesArgs(PublishedSkillVersionArgs):
    roles: list[SkillRole] = Field(max_length=5, description="要添加、移除或替换成的角色列表。")
    action: RoleAction = Field(default="replace", description="add 添加、remove 移除、replace 替换。")


class SkillResourceArgs(SkillToolArgs):
    path: PackagePath = Field(description="文件在 Skill 包内的相对路径。")


class DraftFileArgs(SkillNameArgs, SkillResourceArgs):
    pass


class CopyDraftFileArgs(DraftFileArgs, ImportSkillDraftArgs):
    pass


class AuthoringGuideArgs(SkillToolArgs):
    section: GuideSection = Field(description="按需加载技能描述、参考资料、试跑用例指南或完整的 Skill 格式规范。")


class RunSkillScriptArgs(SkillResourceArgs):
    path: PackagePath = Field(description="要执行的脚本在 Skill 包内的相对路径。")
    arguments: list[ScriptArgument] | None = Field(
        default=None, max_length=32, description="传给脚本的参数列表，最多 32 项。"
    )
    inputs: dict[str, str] | None = Field(
        default=None, max_length=16, description="输入文件相对路径及文本，合计不超过 64 KiB。"
    )
    outputs: list[PackagePath] | None = Field(
        default=None, max_length=8, description="执行后要读取的产物相对路径，最多 8 项。"
    )

    @field_validator("inputs")
    @classmethod
    def _input_bytes(cls, inputs: dict[str, str] | None) -> dict[str, str] | None:
        if inputs:
            for path in inputs:
                _package_path(path)
            try:
                total_bytes = sum(len(text.encode("utf-8")) for text in inputs.values())
            except UnicodeError as exc:
                raise ValueError("输入文件须为可编码成 UTF-8 的文本") from exc
            if total_bytes > 65536:
                raise ValueError("脚本输入文件合计不能超过 64 KiB")
        return inputs


class RunAssignedSkillScriptArgs(SkillNameArgs, RunSkillScriptArgs):
    pass


class DownloadGithubPathArgs(SkillToolArgs):
    repository: str = Field(max_length=140, description="GitHub 仓库，使用 owner/repo 格式。")
    path: str = Field(description="仓库内的相对文件或目录路径。空字符串表示仓库根目录。")
    ref: str | None = Field(default=None, max_length=256, description="分支、标签或提交。默认使用默认分支。")

    @field_validator("repository")
    @classmethod
    def _repository(cls, value: str) -> str:
        if not _REPO.fullmatch(value) or value.split("/")[1] in {".", ".."}:
            raise ValueError("GitHub 仓库请使用 owner/repo 格式")
        return value

    @field_validator("path")
    @classmethod
    def _relative_path(cls, value: str) -> str:
        try:
            return relative_path(value) if value else ""
        except ValueError as exc:
            raise ValueError("请提供仓库内相对路径") from exc

    @field_validator("ref")
    @classmethod
    def _ref(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("分支、标签或提交不能为空白")
        return value


class PrepareSkillDependencyArgs(SkillToolArgs):
    command: str = Field(pattern=CLI_NAME_PATTERN, description="单个 CLI 命令名，不含选项。")
    action: DependencyAction = Field(default="check", description="check 检查，install 安装。")
    manager: DependencyManager = Field(default="uv", description="从 uv 或 npm 安装依赖。")
    package: str | None = Field(default=None, description="安装时传包名，可同时指定版本。")
    release_url: str | None = Field(default=None, description="uv 可使用的 GitHub Release 归档地址。")
    version_flag: VersionFlag = Field(default="--version", description="用于检查 CLI 版本的参数。")

    @model_validator(mode="after")
    def _dependency_source(self) -> PrepareSkillDependencyArgs:
        if self.action == "install":
            validate_dependency_package(self.manager, self.package, self.release_url)
        return self
