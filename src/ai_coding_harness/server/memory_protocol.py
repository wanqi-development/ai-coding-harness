"""Strict wire contracts for the memory graph. No model-supplied identifiers at draft time."""

from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from ai_coding_harness.tools.memory import MAX_DOCUMENT, MAX_FIELD

from .memory_diagnostics import MemoryRuleError


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MemoryRuleError("JSON 对象包含重复键。", "duplicate_key")
        result[key] = value
    return result


def decode_object(raw: str) -> dict:
    value = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(value, dict):
        raise json.JSONDecodeError("预期 JSON 对象。", raw, 0)
    return value


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


PathText = Annotated[str, Field(min_length=1, max_length=4096)]
Sources = Annotated[list[PathText], Field(min_length=1, max_length=20)]
Query = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class Directory(WireModel):
    action: Literal["list_directory"]
    path: PathText


class ReadFile(WireModel):
    action: Literal["read_file"]
    path: PathText
    start_line: int = Field(ge=1, le=2**31 - 1)
    end_line: int = Field(ge=1, le=2**31 - 1)

    @model_validator(mode="after")
    def check_range(self):
        if self.end_line < self.start_line:
            raise ValueError("读取行范围无效。")
        return self


class Search(WireModel):
    action: Literal["search_paths", "search_code"]
    query: Query
    limit: int = Field(ge=1, le=100)


ReadAction = Annotated[Directory | ReadFile | Search, Field(discriminator="action")]
_READ = TypeAdapter(ReadAction)


def parse_read(raw: str, allowed_paths: set[str], *, excluded=()) -> ReadAction:
    """Only resolve against the filtered tree of the pinned commit."""
    request = _READ.validate_python(decode_object(raw))
    if isinstance(request, (Directory, ReadFile)):
        path = PurePosixPath(request.path)
        if (path.is_absolute() or ".." in path.parts or "\\" in request.path
                or path.as_posix() != request.path):
            raise MemoryRuleError("无效的仓库相对路径。", "invalid_read_path", "path")
        if isinstance(request, Directory):
            if not any(path in PurePosixPath(p).parents for p in allowed_paths):
                raise MemoryRuleError("目录不在允许的快照范围内。", "directory_unavailable", "path")
        elif request.path not in allowed_paths and request.path not in excluded:
            raise MemoryRuleError("文件不在允许的快照范围内。", "file_unavailable", "path")
    return request


class DraftBody(WireModel):
    content: str = Field(min_length=1, max_length=MAX_DOCUMENT, pattern=r"\S")
    source_paths: Sources


# Profile values occupy exactly one Markdown field. Reject additional lines
# (including Unicode line separators) so values cannot inject another label.
ProfileValue = Annotated[str, Field(min_length=1, max_length=MAX_FIELD, pattern=r"\S")]


class ProfileContent(WireModel):
    tech_stack: ProfileValue | None
    startup: ProfileValue | None
    test_build: ProfileValue | None
    conventions: ProfileValue | None

    @field_validator("*")
    @classmethod
    def single_line(cls, value: str | None) -> str | None:
        if value is not None and value.splitlines() != [value]:
            raise ValueError("基本信息字段必须为单行文本。")
        return value


class ProfileBody(WireModel):
    content: ProfileContent
    source_paths: Sources


# The trusted plan, never the returned shape or number alone, selects the body schema.
BatchPayload = TypeAdapter(dict[Annotated[str, Field(pattern=r"^D[0-9]{3}$")], dict])
