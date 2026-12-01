#!/usr/bin/env python3
"""Copy retained standalone workspaces from DrvFS to a native WSL root."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID


def workspace_ids(database: Path) -> set[str]:
    if not database.is_file():
        return set()
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=5) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        if not columns:
            return set()
        workspace = "workspace_id" if "workspace_id" in columns else "NULL"
        return {
            str(UUID(inherited or public_id))
            for public_id, inherited in db.execute(
                f"SELECT public_id, {workspace} FROM sessions WHERE status IN ('active', 'archived')"
            )
        }


def inventory(root: Path, *, hash_files: bool) -> tuple[int, dict]:
    total = 0
    entries = {}
    for current, dirs, files in os.walk(root, onerror=_raise):
        for name in (*dirs, *files):
            path = Path(current) / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                entries[relative] = ("link", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                entries[relative] = ("directory",)
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                if hash_files:
                    with path.open("rb") as stream:
                        entries[relative] = ("file", hashlib.file_digest(stream, "sha256").digest())
            else:
                raise ValueError(f"工作区包含无法迁移的文件类型：{path}")
    return total, entries


def _raise(error: OSError) -> None:
    raise error


def git_state(workspace: Path) -> dict:
    snapshots = {}
    candidates = (workspace, *workspace.iterdir())
    for repo in candidates:
        if not repo.is_dir() or repo.is_symlink() or not (repo / ".git").exists():
            continue

        def git(*args: str, check: bool = True) -> bytes:
            result = subprocess.run(
                ["git", "-c", f"safe.directory={repo}", "-c", "core.fsmonitor=false",
                 "-C", str(repo), *args],
                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check, timeout=30,
            )
            return result.stdout

        top = Path(os.fsdecode(git("rev-parse", "--show-toplevel").strip())).resolve()
        common = Path(os.fsdecode(git(
            "rev-parse", "--path-format=absolute", "--git-common-dir"
        ).strip())).resolve()
        if top != repo or not common.is_relative_to(workspace):
            raise ValueError(f"仓库引用了工作区外的 Git 路径：{repo}")
        snapshots[repo.relative_to(workspace).as_posix()] = (
            git("rev-parse", "--verify", "HEAD", check=False),
            git("symbolic-ref", "-q", "HEAD", check=False),
            git("status", "--porcelain=v1", "-z", "--untracked-files=all"),
        )
    return snapshots


def copy_workspace(source: Path, target: Path, receipt: Path) -> int:
    before = git_state(source)
    _, original = inventory(source, hash_files=True)
    if target.exists():
        _, existing = inventory(target, hash_files=True)
        if existing != original or git_state(target) != before:
            raise ValueError(f"目标工作区已有不同内容，请核对：{target}")
    else:
        with TemporaryDirectory(prefix=f".{target.name}-", dir=target.parent) as temporary:
            staging = Path(temporary) / "workspace"
            shutil.copytree(source, staging, symlinks=True)
            _, copied = inventory(staging, hash_files=True)
            _, current = inventory(source, hash_files=True)
            if copied != original or current != original or git_state(staging) != before:
                raise ValueError(f"文件内容或 Git 状态未通过核对：{source}")
            if target.exists() or target.is_symlink():
                raise ValueError(f"目标已被创建，请核对：{target}")
            staging.rename(target)
    receipt.touch(exist_ok=True)
    return len(before)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--workspace-id", type=UUID, action="append")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="停服后复制并核对所选工作区")
    mode.add_argument("--check", action="store_true", help="启动前确认已有工作区均完成迁移")
    args = parser.parse_args()
    source, destination = args.source.resolve(), args.destination.resolve()
    if source == destination and args.check:
        return 0
    if source.is_relative_to(destination) or destination.is_relative_to(source):
        parser.error("源和目标必须是不同且互不嵌套的目录")
    try:
        ids = workspace_ids(args.db.resolve())
        requested = {str(value) for value in args.workspace_id or ()}
        if requested - ids:
            raise ValueError("指定的工作区不属于可续接会话")
        pending = []
        for workspace_id in sorted(requested or ids):
            old = source / workspace_id
            target = destination / workspace_id
            receipt = destination / f".migrated-{workspace_id}"
            if old.is_symlink() or target.is_symlink() or receipt.is_symlink():
                raise ValueError(f"工作区或迁移标记是符号链接：{workspace_id}")
            if not old.is_dir():
                if workspace_id in requested:
                    raise ValueError(f"旧工作区目录不存在：{old}")
                continue
            if receipt.is_file() and target.is_dir():
                print(f"已迁移 {workspace_id}  {target}")
                continue
            pending.append((old, target, receipt))
            if not args.check:
                size, _ = inventory(old, hash_files=False)
                print(f"{'待核对已有目标' if target.exists() else '待迁移'} {size} 字节  {old} -> {target}")
        if args.check and pending:
            print("还有 Windows 工作区待迁移。请执行 docs/standalone-wsl.md 中的迁移命令。", file=sys.stderr)
            return 1
        if args.apply and pending:
            destination.mkdir(mode=0o700, parents=True, exist_ok=True)
            required = sum(inventory(old, hash_files=False)[0] for old, target, _ in pending if not target.exists())
            if required > shutil.disk_usage(destination).free:
                raise ValueError(f"WSL 空间不足，迁移至少需要 {required} 字节")
            for old, target, receipt in pending:
                count = copy_workspace(old, target, receipt)
                print(f"已核对 {count} 个仓库的 HEAD、分支和状态并完成迁移  {target}")
        if not args.check and not pending:
            print("没有待迁移的工作区。")
        return 0
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"工作区迁移失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
