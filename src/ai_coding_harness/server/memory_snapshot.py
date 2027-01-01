"""Read selected source blobs from one immutable Git tree, never from a task worktree."""

from __future__ import annotations

import base64
import re
import shlex
from dataclasses import dataclass
from datetime import timedelta
from itertools import zip_longest
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from ai_coding_harness.safety.redact import redact

from .memory_diagnostics import MemoryRuleError
from .memory_progress import current, record
from .memory_requests import ask, fits, parallel

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_PRIVATE = re.compile(
    r"(^|[./_-])(env|secrets?|credentials?|passwords?|tokens?|private|id_rsa|id_ed25519)([./_-]|$)",
    re.IGNORECASE,
)
_SKIP = {"node_modules", "vendor", "dist", "build", "target", "__pycache__", "coverage"}
_SOURCE = {
    ".md", ".rst", ".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".rs", ".go", ".java",
    ".kt", ".scala", ".rb", ".php", ".swift", ".cs", ".c", ".cpp", ".h", ".hpp", ".sh",
    ".toml", ".xml", ".yaml", ".yml", ".sql", ".proto", ".graphql", ".dart", ".svelte",
    ".gradle", ".ex", ".exs", ".mod", ".html", ".lua", ".fs", ".clj", ".zig",
}
_MANIFESTS = {
    "readme", "readme.md", "package.json", "go.mod", "pyproject.toml", "pom.xml",
    "cargo.toml", "makefile", "dockerfile", "requirements.txt", "gemfile", "composer.json",
}
EXCLUSION_REASONS = frozenset({"binary_file_excluded", "generated_file_excluded", "invalid_utf8", "empty_file"})
_MAX_FILES = 80
_MAX_BYTES = 32 * 1024
_READER = Path(__file__).with_name("_memory_blobs.py").read_text(encoding="utf-8")
_SELECT = """从本组路径按重要程度选取能说明模块边界、入口、业务、契约和测试的文件。优先覆盖不同子目录，
最多选择 limit 个，不得改写路径，返回 {"paths":["相对路径"]}。"""


@dataclass(frozen=True)
class MemorySnapshot:
    commit: str
    paths: tuple[str, ...]
    excerpts: dict[str, str]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(min_length=1, max_length=_MAX_FILES)


def _path_groups(model, paths):
    data = {"limit": _MAX_FILES, "paths": paths}
    if len(paths) <= 128 and fits(model, _SELECT, data):
        yield paths
        return
    if len(paths) <= 1:
        raise ValueError("仓库路径超出模型输入预算。")
    # Prefer a nearby directory boundary, even if its two sides have different sizes.
    middle = len(paths) // 2
    boundaries = (i for i in range(max(1, middle // 2), min(len(paths), middle + middle // 2 + 1))
                  if paths[i - 1].rpartition("/")[0] != paths[i].rpartition("/")[0])
    half = min(boundaries, key=lambda i: abs(i - middle), default=middle)
    yield from _path_groups(model, paths[:half])
    yield from _path_groups(model, paths[half:])


async def _select(model, ordered):
    if len(ordered) <= _MAX_FILES:
        return ordered
    # Adjacent paths belong to the same directory. Every eligible path reaches a selection request.
    groups = list(_path_groups(model, ordered))
    quota = (_MAX_FILES + len(groups) - 1) // len(groups)

    async def rank(paths):
        # Allow a few extra candidates to fill slots left by sparse directories.
        limit = min(len(paths), _MAX_FILES, 2 * quota)
        response = await ask(model, _SELECT, {"limit": limit, "paths": paths})
        choices = Selection.model_validate_json(response).paths
        if len(choices) > limit:
            raise ValueError("所选文件超过分组上限。")
        if not set(choices).issubset(paths) or len(set(choices)) != len(choices):
            raise ValueError("所选文件重复或不在仓库快照中。")
        return choices

    ranked = await parallel(groups, rank)
    # Merge by rank across directories instead of exhausting the budget in the first directory.
    candidates = [path for row in zip_longest(*ranked) for path in row if path]
    if len(groups) > _MAX_FILES:
        # More groups than slots: compare their best candidates in another bounded round.
        winners = [group[0] for group in ranked]
        if len(winners) >= len(ordered):
            raise ValueError("模型窗口不足以合并目录选择。")
        return await _select(model, winners)
    return candidates[:_MAX_FILES]


def _sources(tree: str, terms: tuple[str, ...]) -> dict[str, str]:
    files = {}
    for line in tree.splitlines():
        meta, sep, path = line.partition("\t")
        if not sep or not meta.startswith(("100644 blob ", "100755 blob ")):
            continue
        oid = meta.split()[-1]
        p = PurePosixPath(path)
        if (not _SHA.fullmatch(oid) or p.is_absolute() or path != p.as_posix()
                or any(x.startswith(".") or x.lower() in _SKIP for x in p.parts)
                or any(x in path for x in ("\\", '"', "\x60", "\r", "\n"))
                or _PRIVATE.search(path) or redact(path, terms) != path
                or p.name.lower().endswith((".min.js", "-lock.yaml", ".lock", ".generated.ts", ".pb.go", "_pb2.py"))
                or (p.suffix.lower() not in _SOURCE and p.name.lower() not in _MANIFESTS)):
            continue
        files[path] = oid
    return files


async def read_snapshot(sandbox, directory, commit: str, model, terms: tuple[str, ...]) -> MemorySnapshot:
    files = await source_tree(sandbox, directory, commit, terms)
    if not files:
        raise ValueError("没有可用于初始化的仓库资料。")
    ordered = sorted(files, key=lambda x: (
        PurePosixPath(x).name.lower() not in _MANIFESTS, x,
    ))
    selected = await _select(model, ordered)
    excerpts = await read_excerpts(sandbox, directory, files, selected, terms)
    if not excerpts:
        raise ValueError("未取得有效代码证据。")
    return MemorySnapshot(commit, tuple(ordered), excerpts)


async def read_excerpts(sandbox, directory, files, selected, terms):
    """Read a program-selected subset of the already filtered tree."""
    if any(not _SHA.fullmatch(files[path]) for path in selected):
        raise ValueError("仓库对象标识无效。")
    excerpts = {}
    # Send only validated object IDs to the isolated reader. Keep sandbox responses bounded.
    for start in range(0, len(selected), 8):
        batch = selected[start:start + 8]
        record("read_excerpts", count=len(batch))
        objects = " ".join(files[path] for path in batch)
        output = await run_git(sandbox, directory,
            f"python3 -I -c {shlex.quote(_READER)} {_MAX_BYTES} <<'BLOBS'\n{objects}\nBLOBS"
        )
        for path, line in zip(batch, output.splitlines(), strict=True):
            oid, sep, data = line.partition(":")
            if not sep or oid != files[path]:
                raise ValueError("仓库快照读取不完整。")
            raw = base64.b64decode(data, validate=True)
            if len(raw) > _MAX_BYTES:
                raise ValueError("仓库快照文件超出读取上限。")
            if b"\0" in raw or not raw.strip():
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            excerpts[path] = redact(text, terms)
    return excerpts


async def run_git(sandbox, directory, script):
    result = await sandbox.run(
        "set -eu\nexport GIT_NO_REPLACE_OBJECTS=1 GIT_NO_LAZY_FETCH=1\ncd " + shlex.quote(str(directory)) + "\n" + script,
        timeout=timedelta(seconds=60),
    )
    if result.exit_code:
        raise MemoryRuleError("无法读取仓库提交快照。", "snapshot_read_failed")
    return result.stdout or ""


async def _screen(sandbox, directory, candidates, excluded):
    progress = current.get()
    known = progress.blob_status if progress else {}
    pending = list(dict.fromkeys(oid for oid in candidates.values() if oid not in known))
    for start in range(0, len(pending), 512):
        batch = pending[start:start + 512]
        objects = " ".join(batch)
        output = await run_git(
            sandbox, directory,
            f"python3 -I -c {shlex.quote(_READER)} {_MAX_BYTES} scan <<'BLOBS'\n{objects}\nBLOBS",
        )
        for expected, row in zip(batch, output.splitlines(), strict=True):
            oid, sep, encoded = row.partition(":")
            if not sep or oid != expected:
                raise MemoryRuleError("预检对象与固定提交不符。", "object_mismatch", "path")
            status = base64.b64decode(encoded, validate=True).decode("ascii")
            if status != "ok" and status not in EXCLUSION_REASONS:
                raise MemoryRuleError("仓库快照预检返回无效。", "snapshot_read_failed")
            known[oid] = status

    files = {}
    for path, oid in candidates.items():
        if known[oid] == "ok":
            files[path] = oid
        elif excluded is not None:
            excluded[path] = known[oid]
    record("source_tree", count=len(files), excluded=len(candidates) - len(files), scanned=len(pending))
    return files


async def source_tree(sandbox, directory, commit, terms, excluded=None):
    if not _SHA.fullmatch(commit):
        raise ValueError("仓库快照提交无效。")
    tree = await run_git(sandbox, directory,
        f'test "$(git cat-file -t {commit})" = commit\n'
        f"git -c core.quotePath=false ls-tree -r {commit}"
    )
    return await _screen(sandbox, directory, _sources(tree, terms), excluded)
