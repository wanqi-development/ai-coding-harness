"""Sandbox-side task file inspection. No command execution or symlink traversal."""

import json
import os
import stat
import sys
from pathlib import Path, PurePosixPath

BLOCKED = {".git", ".secrets", ".git-credentials"}
remaining = 24000


def emit(line):
    global remaining
    if len(line) > remaining:
        print(line[:remaining], "\n[结果截断]")
        sys.exit(0)
    print(line)
    remaining -= len(line) + 1


def open_regular(path):
    """Pin each parent while opening the next component in the Linux sandbox."""
    if os.name == "posix":
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        directory = os.open(".", flags)
        try:
            for part in path.parts[:-1]:
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
    else:
        if path.resolve(strict=True) != Path.cwd() / path:
            raise ValueError
        fd = os.open(path, os.O_RDONLY)
    return os.fdopen(fd, "rb")


def inspect_file(path, operation, options):
    if operation == "glob":
        if matches(path, options["pattern"]):
            emit(path.as_posix())
        return
    if options.get("glob") and not matches(path, options["glob"]):
        return
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError
    with open_regular(path) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        count = 0
        offset = options.get("offset", 0)
        mode = options.get("output_mode", "files_with_matches")
        for index, raw in enumerate(iter(lambda: stream.readline(1048577), b"")):
            if len(raw) > 1048576:
                raise ValueError
            if b"\0" in raw:
                if operation == "read_file":
                    raise ValueError
                return
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if operation == "read_file":
                if index >= offset + options.get("limit", 100):
                    break
                if index >= offset:
                    emit(f"{index + 1}\t{text}")
            elif options["pattern"] in text:
                count += 1
                if mode == "files_with_matches":
                    emit(path.as_posix())
                    return
                if mode == "content":
                    emit(f"{path.as_posix()}:{index + 1}:{text}")
        if count and mode == "count":
            emit(f"{path.as_posix()}:{count}")


def matches(path, pattern):
    return path.match(pattern) or (pattern.startswith("**/") and path.match(pattern[3:]))


def inspect(operation, relative, options):
    parts = PurePosixPath(relative).parts
    if PurePosixPath(relative).is_absolute() or set(parts) & (BLOCKED | {".."}):
        raise ValueError
    path = Path(".")
    for part in parts:
        path /= part
        if path.is_symlink() or (path / ".git").exists():
            raise ValueError
    if path.resolve(strict=True) != Path.cwd() / path:
        raise ValueError
    if operation == "ls" and not path.is_dir():
        raise ValueError
    if operation == "read_file" or path.is_file():
        inspect_file(path, operation, options)
        return
    for directory, dirs, files in os.walk(path):
        parent = Path(directory)
        dirs[:] = sorted(d for d in dirs if d not in BLOCKED and not (parent / d).is_symlink()
                         and not (parent / d / ".git").exists())
        if operation == "ls":
            for d in dirs:
                emit(d + "/")
        for name in sorted(files):
            entry = parent / name
            if name in BLOCKED or not stat.S_ISREG(entry.lstat().st_mode):
                continue
            if operation == "ls":
                emit(name)
            else:
                inspect_file(entry, operation, options)
        if operation == "ls":
            break


if __name__ == "__main__":
    try:
        inspect(*json.load(sys.stdin))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        sys.exit(48)
