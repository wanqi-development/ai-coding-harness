"""Validate and identify versioned Agent Skills packages."""

from __future__ import annotations

import hashlib
import json
import re
from base64 import b64decode, b64encode
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

SkillRole = Literal["qa", "planner", "coder", "reviewer", "orchestrate"]
DEFAULT_BUILTINS = {
    "repo-bootstrap-analysis": {"qa", "planner", "orchestrate"},
    "requirement-clarifier": {"planner"},
    "code-tracing-analysis": {"qa"},
    "ai-coding-implementation": {"coder"},
    "code-review": {"reviewer", "orchestrate"},
}
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_DOCUMENT = re.compile(r"\A---\s*\n(.*?)\n---[ \t]*\n(.*)\Z", re.DOTALL)
MAX_SKILL_FILES = 256
MAX_SKILL_FILE_BYTES = 8 * 1024 * 1024
MAX_SKILL_BYTES = 24 * 1024 * 1024


def valid_name(name: str) -> bool:
    return len(name) <= 64 and _NAME.fullmatch(name) is not None


def valid_package_path(path: str) -> bool:
    return (
        bool(path)
        and len(path) <= 512
        and "\\" not in path
        and ":" not in path
        and all(ord(char) >= 32 and ord(char) != 127 for char in path)
        and all(part.casefold() not in {"", ".", "..", ".git"} for part in path.split("/"))
    )


def file_kind(path: str) -> str:
    if path == "SKILL.md":
        return "skill"
    return {"references": "reference", "scripts": "script", "assets": "asset"}.get(
        path.partition("/")[0], "resource"
    )


class SkillSpecError(ValueError):
    """The bundle cannot be published or loaded."""


class SkillCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=3000, description="交给试跑 Agent 的用户请求。")
    should_trigger: bool = Field(description="该请求是否应该触发 Skill。")
    expected: str = Field(min_length=1, max_length=1500, description="可据此判定试跑是否成功的预期。")
    scripts: list[str] = Field(
        default_factory=list, max_length=8, description="应触发用例须实际运行的包内脚本相对路径。"
    )


class SkillFile(BaseModel):
    content: bytes
    executable: bool = False

    def pack(self) -> dict:
        return {"content": b64encode(self.content).decode("ascii"), "executable": self.executable}


class SkillPackage(BaseModel):
    document: str = Field(min_length=1, max_length=32_000)
    files: dict[str, SkillFile] = Field(default_factory=dict, max_length=MAX_SKILL_FILES - 1)

    @classmethod
    def restore(cls, document: str, files: dict | None, references: dict[str, str]) -> SkillPackage:
        if files is None:
            return cls(
                document=document,
                files={
                    path: SkillFile(content=text.encode("utf-8"))
                    for path, text in references.items()
                },
            )
        return cls(
            document=document,
            files={
                path: SkillFile(
                    content=b64decode(value["content"], validate=True),
                    executable=value["executable"],
                )
                for path, value in files.items()
            },
        )

    def pack(self) -> dict:
        return {path: file.pack() for path, file in self.files.items()}

    @property
    def references(self) -> dict[str, str]:
        result = {}
        for path, file in self.files.items():
            if path.startswith("references/") and path.lower().endswith(".md"):
                try:
                    result[path] = file.content.decode("utf-8")
                except UnicodeDecodeError:
                    continue
        return result

    def metadata(self) -> tuple[str, str]:
        document = self.document.replace("\r\n", "\n")
        match = _DOCUMENT.fullmatch(document)
        if not match or not match[2].strip():
            raise SkillSpecError("SKILL.md 需要 YAML 文件头和说明正文")
        try:
            frontmatter = yaml.safe_load(match[1])
        except (yaml.YAMLError, RecursionError) as exc:
            raise SkillSpecError("SKILL.md 文件头不是有效的 YAML") from exc
        if not isinstance(frontmatter, dict):
            raise SkillSpecError("SKILL.md 文件头必须是键值对象")
        fields = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
        if set(frontmatter) - fields:
            raise SkillSpecError("SKILL.md 包含 Agent Skills 未定义的文件头字段")
        name = frontmatter.get("name")
        description = frontmatter.get("description")
        if not isinstance(name, str) or not valid_name(name):
            raise SkillSpecError("Skill 名称必须由小写字母、数字和单个连字符组成，最多 64 字符")
        if not isinstance(description, str) or not description.strip() or len(description) > 1024:
            raise SkillSpecError("description 必须描述适用场景，最多 1024 字符")
        metadata = frontmatter.get("metadata", {})
        if not isinstance(metadata, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in metadata.items()
        ):
            raise SkillSpecError("metadata 只支持字符串键值")
        for field in ("license", "compatibility", "allowed-tools"):
            if field in frontmatter and not isinstance(frontmatter[field], str):
                raise SkillSpecError(f"{field} 必须是文本")
        if "compatibility" in frontmatter and not 1 <= len(frontmatter["compatibility"]) <= 500:
            raise SkillSpecError("compatibility 须为 1 到 500 个字符")
        seen = {"skill.md"}
        for path in self.files:
            if not valid_package_path(path) or path.casefold() in seen:
                raise SkillSpecError(f"Skill 文件路径无效或重复：{path}")
            seen.add(path.casefold())
        if any(len(file.content) > MAX_SKILL_FILE_BYTES for file in self.files.values()):
            raise SkillSpecError("单个 Skill 文件不能超过 8 MiB")
        if (
            len(self.document.encode("utf-8"))
            + sum(len(file.content) for file in self.files.values())
            > MAX_SKILL_BYTES
        ):
            raise SkillSpecError("Skill 包不能超过 24 MiB")
        return name, description.strip()

    @property
    def digest(self) -> str:
        content = json.dumps(
            {
                "document": self.document,
                "files": {
                    name: [hashlib.sha256(file.content).hexdigest(), file.executable]
                    for name, file in self.files.items()
                },
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(content.encode("utf-8")).hexdigest()
