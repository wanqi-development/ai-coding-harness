"""Prepare Skill CLI dependencies in the current session sandbox."""

from __future__ import annotations

import re
import shlex
from datetime import timedelta
from typing import Literal

from ai_coding_harness.constants.paths import SKILL_CREATOR_DIR
from ai_coding_harness.sandbox.proxy import OpenSandboxProxy

CLI_NAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$"
_COMMAND = re.compile(CLI_NAME_PATTERN)
_VERSION = r"[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,79}"
_PYTHON = re.compile(rf"[a-zA-Z0-9][a-zA-Z0-9_.-]*(?:=={_VERSION})?")
_NPM = re.compile(rf"(?:@[a-z0-9_.-]+/)?[a-z0-9][a-z0-9_.-]*(?:@{_VERSION})?")
_RELEASE = re.compile(
    r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*/releases/"
    r"(?:latest/download|download/[A-Za-z0-9][A-Za-z0-9_.+-]*)/"
    r"[A-Za-z0-9][A-Za-z0-9_.-]*(?:\.whl|\.zip|\.tar\.gz)"
)


def validate_dependency_package(manager: str, package: str | None, release_url: str | None) -> str:
    """
    Validate the package name or release URL.
    but only GitHub Release is supported.
    """
    matcher = _PYTHON if manager == "uv" else _NPM
    if not package or len(package) > 200 or not matcher.fullmatch(package):
        raise ValueError("安装需要提供有效的 package，可带明确版本")
    if release_url and (
        manager != "uv" or len(release_url) > 512 or not _RELEASE.fullmatch(release_url)
    ):
        raise ValueError("release_url 须为 GitHub Release 上的 Python wheel 或源代码归档")
    return package


def build_skill_dependency_preparer(sandbox: OpenSandboxProxy, session_id: str):
    root = f"{SKILL_CREATOR_DIR}/dependencies/{session_id}"
    bins = (f"{root}/bin", f"{root}/npm/node_modules/.bin")
    search_path = f'export PATH={shlex.quote(":".join(bins))}:"$PATH"'

    async def check(command: str, version_flag: str) -> dict:
        """
        Check a Skill CLI is available.
        first use command -v {command} to check if it's in PATH.
        then use {command} {version_flag} to check the version.
        """
        result = await sandbox.run(
            f"{search_path}; command -v {shlex.quote(command)}",
            timeout=timedelta(seconds=10),
        )
        path = result.stdout.strip()
        if not result.ok or not path.startswith("/") or "\n" in path:
            return {"available": False}
        result = await sandbox.run(
            f"{search_path}; {shlex.join([path, version_flag])}",
            timeout=timedelta(seconds=15),
        )
        return {
            "available": True,
            "path": path,
            "verified": result.ok,
            "version_output": (result.stdout or result.stderr).strip()[:2000],
        }

    async def prepare_skill_dependency(
        command: str,
        action: Literal["check", "install"] = "check",
        manager: Literal["uv", "npm"] = "uv",
        package: str | None = None,
        release_url: str | None = None,
        version_flag: Literal["--version", "-V", "version"] = "--version",
    ) -> dict:
        """Check a Skill CLI or install it into this session. Use package for a registry package, or a GitHub release archive with uv."""
        if not _COMMAND.fullmatch(command):
            return {"error": "请提供单个 CLI 命令名"}
        if action == "install":
            try:
                package = validate_dependency_package(manager, package, release_url)
            except ValueError as exc:
                return {"error": str(exc)}
        current = await check(command, version_flag)
        if action == "check":
            return current
        assert package is not None
        pinned = ("==" in package) if manager == "uv" else ("@" in package[1:])
        if current.get("verified") and not (pinned or release_url):
            return {**current, "installed": False}
        env = {
            "HOME": f"{root}/home",
            "UV_TOOL_DIR": f"{root}/uv/tools",
            "UV_TOOL_BIN_DIR": bins[0],
            "UV_CACHE_DIR": f"{root}/uv/cache",
            "UV_PYTHON_INSTALL_DIR": f"{root}/uv/python",
            "UV_NO_PROGRESS": "1",
            "UV_NO_CONFIG": "1",
            "NPM_CONFIG_CACHE": f"{root}/npm/cache",
            "NPM_CONFIG_USERCONFIG": "/dev/null",
        }
        install = (
            ["uv", "tool", "install", *(["--from", release_url] if release_url else []), package]
            if manager == "uv"
            else [
                "npm",
                "install",
                "--prefix",
                f"{root}/npm",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--",
                package,
            ]
        )
        result = await sandbox.run(
            f"mkdir -p -- {shlex.quote(env['HOME'])} && cd -- {shlex.quote(root)} && "
            f"{search_path} && {shlex.join(install)}",
            envs=env,
            timeout=timedelta(seconds=120),
        )
        if not result.ok:
            return {"error": "依赖安装失败", "detail": (result.stderr or result.stdout)[-2000:]}
        verified = await check(command, version_flag)
        if not any(verified.get("path", "").startswith(f"{directory}/") for directory in bins):
            return {"error": "安装完成，但会话目录里未找到指定 CLI"}
        return {**verified, "installed": True}

    return prepare_skill_dependency
