"""Identify build/test commands and snapshot their effective Git workspace inputs."""

from __future__ import annotations

import posixpath
import re
import shlex

from deepagents.backends.protocol import BackendProtocol

_SHELL_CONTROL = re.compile(r"[;&|<>`$\n]")
_BUILD_GOALS = frozenset({"test", "test-compile", "compile", "verify", "package", "build", "check"})
_REMOTE_GOALS = frozenset({"deploy", "publish", "release", "push", "upload"})
_PROBE = r"""
import hashlib
import os
import stat
import subprocess
from pathlib import Path

root = Path.cwd().resolve()
generated = {
    "target", "node_modules", "dist", "logs", ".gradle", ".cache",
    ".pytest_cache", ".ruff_cache", "__pycache__",
}

def git(*args):
    return subprocess.check_output(("git", "--no-optional-locks", *args))

def relevant(raw):
    path = Path(os.fsdecode(raw))
    return (
        not any(part in generated for part in path.parts[:-1])
        and not path.name.endswith((".log", ".pyc"))
        and path.name != ".env"
        and not path.name.startswith(".env.")
    )

items = {}
for line in git("ls-tree", "-r", "-z", "HEAD").split(b"\0"):
    if line:
        metadata, name = line.split(b"\t", 1)
        if relevant(name):
            mode, _, oid = metadata.split(b" ")
            items[name] = (mode, oid)

algorithm = git("rev-parse", "--show-object-format").decode().strip()
changed = git(
    "diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", "HEAD", "--",
)
untracked = git("ls-files", "--others", "--exclude-standard", "-z", "--")
for name in set(changed.split(b"\0") + untracked.split(b"\0")):
    if not name or not relevant(name):
        continue
    path = root / os.fsdecode(name)
    try:
        if not path.parent.resolve().is_relative_to(root):
            items.pop(name, None)
            continue
        attributes = path.lstat()
    except FileNotFoundError:
        items.pop(name, None)
        continue
    blob = hashlib.new(algorithm)
    mode = attributes.st_mode
    if stat.S_ISLNK(mode):
        target = os.fsencode(os.readlink(path))
        blob.update(f"blob {len(target)}\0".encode())
        blob.update(target)
        items[name] = (b"120000", blob.hexdigest().encode())
    elif stat.S_ISREG(mode):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as file:
            opened = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (attributes.st_dev, attributes.st_ino)
            ):
                raise RuntimeError("Validation input changed while reading")
            blob.update(f"blob {opened.st_size}\0".encode())
            while chunk := file.read(128 * 1024):
                blob.update(chunk)
        file_mode = b"100755" if mode & stat.S_IXUSR else b"100644"
        items[name] = (file_mode, blob.hexdigest().encode())
    elif name in items and items[name][0] == b"160000":
        submodule = git("-C", str(path), "rev-parse", "HEAD").strip()
        items[name] = (b"160000", submodule)
    else:
        items.pop(name, None)

digest = hashlib.sha256()
for name, (mode, oid) in sorted(items.items()):
    digest.update(name + b"\0" + mode + b" " + oid + b"\0")
print(digest.hexdigest())
"""


def is_validation_command(command: str, repo_dir: str = "") -> bool:
    """Treat simple local build/test invocations specially, keeping shell writes on the normal path."""
    if "\n" in command or "\r" in command:
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    cwd = repo_dir
    if len(tokens) > 3 and tokens[0] == "cd" and tokens[2] == "&&":
        path = tokens[1]
        if _SHELL_CONTROL.search(path):
            return False
        cwd = posixpath.normpath(posixpath.join(repo_dir, path))
        if repo_dir and not (cwd == repo_dir or cwd.startswith(repo_dir.rstrip("/") + "/")):
            return False
        tokens = tokens[3:]
    if not tokens or any(_SHELL_CONTROL.search(token) for token in tokens):
        return False
    tool = posixpath.basename(tokens[0])
    args = tokens[1:]
    if any(a.split(":", 1)[0] in _REMOTE_GOALS for a in args):
        return False
    if tool in {"mvn", "mvnw", "gradle", "gradlew", "make"}:
        for i, arg in enumerate(args):
            option, _, value = arg.partition("=")
            if not value and option.startswith(("-f", "-C")) and len(option) > 2:
                option, value = option[:2], option[2:]
            if option in {"-f", "--file", "--project-dir", "-C"} and repo_dir:
                if not value and i + 1 == len(args):
                    return False
                path = posixpath.normpath(posixpath.join(cwd, value or args[i + 1]))
                if not (path == repo_dir or path.startswith(repo_dir.rstrip("/") + "/")):
                    return False
        return bool(_BUILD_GOALS.intersection(args))
    if tool in {"pytest", "ctest"} or (tool.startswith("python") and args[:2] == ["-m", "pytest"]):
        return True
    if tool in {"go", "dotnet", "cargo", "uv"}:
        return bool(args) and (args[0] in _BUILD_GOALS or args[:2] == ["run", "pytest"])
    if tool in {"npm", "pnpm", "yarn", "bun"}:
        command_args = args[1:] if args[:1] == ["run"] else args
        return bool(command_args) and command_args[0].split(":", 1)[0] in {"build", "test", "check"}
    return False


async def validation_input_version(backend: BackendProtocol, repo_dir: str) -> str:
    result = await backend.aexecute(
        f"cd {shlex.quote(repo_dir)} && python3 - <<'HARNESS_VALIDATION_INPUT'\n"
        f"{_PROBE}\nHARNESS_VALIDATION_INPUT\n",
        timeout=12,
    )
    value = result.output.strip()
    return value if result.exit_code == 0 and re.fullmatch(r"[0-9a-f]{64}", value) else ""
