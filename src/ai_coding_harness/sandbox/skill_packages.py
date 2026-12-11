"""Read and materialize sandbox Skill directories without changing resource bytes."""

from __future__ import annotations

import json
import shlex
from collections.abc import Awaitable, Callable
from datetime import timedelta

from ai_coding_harness.core.skill_spec import (
    MAX_SKILL_BYTES,
    MAX_SKILL_FILE_BYTES,
    MAX_SKILL_FILES,
    SkillDraft,
    SkillFile,
    SkillSpecError,
    valid_name,
    valid_package_path,
)

_INVENTORY = """import json, os, stat, sys
from pathlib import Path
root = Path(sys.argv[1])
max_files, max_file, max_total = map(int, sys.argv[2:])
if root != root.resolve(strict=True) or not root.is_dir():
    raise ValueError("expected a real directory")
files = []
total = 0
for directory, dirs, names in os.walk(root, followlinks=False):
    for entry in dirs:
        if not stat.S_ISDIR((Path(directory) / entry).lstat().st_mode) or entry.casefold() == ".git":
            raise ValueError("unsupported directory")
    for entry in names:
        item = Path(directory) / entry
        meta = item.lstat()
        total += meta.st_size
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > max_file or total > max_total:
            raise ValueError("unsupported or oversized file")
        files.append([item.relative_to(root).as_posix(), meta.st_size, bool(meta.st_mode & 0o111)])
        if len(files) > max_files:
            raise ValueError("too many files")
print(json.dumps(files, ensure_ascii=True))
"""


async def read_draft(sandbox, root: str, name: str) -> SkillDraft:
    if not valid_name(name):
        raise SkillSpecError("无效的 Skill 名称")
    directory = f"{root}/{name}"
    command = shlex.join(
        [
            "python3",
            "-I",
            "-c",
            _INVENTORY,
            directory,
            str(MAX_SKILL_FILES),
            str(MAX_SKILL_FILE_BYTES),
            str(MAX_SKILL_BYTES),
        ]
    )
    result = await sandbox.run(command, timeout=timedelta(seconds=10))
    if not result.ok:
        raise SkillSpecError("草稿目录无法读取，文件超限或包含不支持的链接、特殊文件")
    inventory = json.loads(result.stdout.replace("\r", "").replace("\n", ""))
    document = None
    files = {}
    for path, expected_size, executable in inventory:
        if not valid_package_path(path):
            raise SkillSpecError(f"无效的 Skill 文件路径：{path}")
        content = await sandbox.read_bytes(f"{directory}/{path}")
        if len(content) != expected_size:
            raise SkillSpecError("草稿在读取期间发生变化，请重新试跑")
        if path == "SKILL.md":
            try:
                document = content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SkillSpecError("SKILL.md 必须是 UTF-8 文本") from exc
        else:
            files[path] = SkillFile(content=content, executable=executable)
    if document is None:
        raise SkillSpecError("草稿根目录缺少 SKILL.md")
    draft = SkillDraft(document=document, files=files)
    actual, _ = draft.metadata()
    if actual != name:
        raise SkillSpecError("Skill 名称必须与草稿目录名一致")
    return draft


async def write_package(sandbox, directory: str, draft: SkillDraft) -> None:
    draft.metadata()
    await sandbox.write_file(f"{directory}/SKILL.md", draft.document.encode("utf-8"), mode=0o644)
    for path, file in draft.files.items():
        await sandbox.write_file(
            f"{directory}/{path}",
            file.content,
            mode=0o755 if file.executable else 0o644,
        )


async def materialize_package(
    sandbox,
    directory: str,
    ready_path: str,
    digest: str,
    load: Callable[[], Awaitable[SkillDraft]],
) -> SkillDraft | None:
    if await sandbox.read_optional_file(ready_path) == digest:
        return None
    draft = await load()
    await write_package(sandbox, directory, draft)
    await sandbox.write_file(ready_path, digest)
    return draft

_SYNC_CHECK = """# skill-sync-manifest
import json, sys
from pathlib import Path
manifest = Path(sys.argv[1])
try:
    entries, cleanup = json.loads(manifest.read_text(encoding="utf-8"))
finally:
    manifest.unlink(missing_ok=True)
needed = {}
for version_id, directory, marker, expected, paths in entries:
    ready = Path(marker)
    if not ready.is_file() or ready.is_symlink() or ready.read_text(encoding="utf-8") != expected:
        needed[version_id] = "marker"
        continue
    root = Path(directory)
    if any(not (root / path).is_file() for path in paths):
        needed[version_id] = "missing_files"
pending_cleanup = []
for version_id, marker, expected in cleanup:
    ready = Path(marker)
    if ready.is_file() and not ready.is_symlink() and ready.read_text(encoding="utf-8") == expected:
        pending_cleanup.append(version_id)
print(json.dumps([needed, pending_cleanup]))
"""

_CLEAN_DRAFT = """# skill-clean-published-draft
import shutil, sys
from pathlib import Path
directory, marker = map(Path, sys.argv[1:3])
expected = sys.argv[3]
if marker.is_file() and not marker.is_symlink() and marker.read_text(encoding="utf-8") == expected:
    if directory.is_dir() and directory.resolve() == directory:
        shutil.rmtree(directory)
    marker.unlink()
"""


async def stale_packages(
    sandbox, manifest_path: str, entries: list[tuple[int, str, str, str, list[str]]],
    cleanup: list[tuple[int, str, str]],
) -> tuple[dict[int, str], list[int]]:
    if not entries:
        return {}, []
    await sandbox.write_file(
        manifest_path, json.dumps([entries, cleanup], ensure_ascii=True), mode=0o600,
    )
    result = await sandbox.run(
        shlex.join(["python3", "-I", "-c", _SYNC_CHECK, manifest_path]),
        timeout=timedelta(seconds=15),
    )
    if not result.ok:
        raise SkillSpecError("Skill 沙箱批量核验失败")
    needed, pending_cleanup = json.loads(result.stdout)
    return {int(key): reason for key, reason in needed.items()}, pending_cleanup


async def clear_published_draft(sandbox, directory: str, marker: str, expected: str) -> None:
    result = await sandbox.run(
        shlex.join(["python3", "-I", "-c", _CLEAN_DRAFT, directory, marker, expected]),
        timeout=timedelta(seconds=15),
    )
    if not result.ok:
        raise SkillSpecError("Skill 已发布，当前会话的草稿目录清理失败")
