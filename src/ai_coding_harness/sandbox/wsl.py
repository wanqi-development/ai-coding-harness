"""WSL2 + bubblewrap local sandbox for the standalone deployment."""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import shlex
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ai_coding_harness.config import Settings
from ai_coding_harness.constants import paths
from ai_coding_harness.sandbox.client import CommandResult

logger = logging.getLogger(__name__)


def _native_io_path(path: Path) -> Path:
    """Allow deep virtual paths on Windows without changing WSL mount paths."""
    if os.name != "nt":
        return path
    absolute = str(path)
    if absolute.startswith("\\\\?\\"):
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


@dataclass(frozen=True)
class WslEntryInfo:
    path: str
    is_dir: bool
    size: int = 0


def _resolver_bind(resolver: Path, mounted_roots: list[Path]) -> list[str]:
    """Make the first resolver link target outside the sandbox mounts visible."""
    if not resolver.is_symlink():
        return []
    try:
        source = resolver.resolve(strict=True)
        if not source.is_file():
            return []
        target = resolver
        while any(target.is_relative_to(root) for root in mounted_roots):
            if not target.is_symlink():
                return []
            target = Path(os.path.normpath(target.parent / target.readlink()))
    except (OSError, RuntimeError):
        return []
    return ["--ro-bind", str(source), str(target)]


class WslSandboxClient:
    """Sandbox client whose files live in one WSL session directory."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_id: str,
        root: Path,
        project_root: Path | None = None,
    ) -> None:
        self._settings = settings
        self._session_id = session_id
        self._root = root
        self._project_root = (
            project_root
            if project_root is not None
            else self._root / "ai_coding" / "project"
        )
        user = settings.wsl_user.strip()
        if not user or "/" in user or user in (".", ".."):
            raise ValueError("invalid WSL sandbox user")
        self._home = f"/home/{user}"

    @property
    def id(self) -> str:
        return f"wsl:{self._session_id}"

    @property
    def root(self) -> Path:
        return self._root

    @property
    def project_root(self) -> Path:
        return self._project_root

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: timedelta | None = None,
        envs: dict[str, str] | None = None,
    ) -> CommandResult:
        args = self._bwrap_command(command=command, cwd=cwd)
        env = {
            "HOME": self._home,
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": os.getenv("LANG", "C.UTF-8"),
            "LC_ALL": os.getenv("LC_ALL", "C.UTF-8"),
            "TERM": os.getenv("TERM", "dumb"),
            # Each command starts a new process, separate from sandbox setup.
            "GIT_ASKPASS": self._settings.git_askpass_path,
            "GIT_TERMINAL_PROMPT": "0",
            **(envs or {}),
        }
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        seconds = (
            timeout.total_seconds()
            if timeout is not None
            else float(self._settings.wsl_command_timeout_seconds)
        )
        try:
            stdout_raw, stderr_raw = await asyncio.wait_for(
                process.communicate(), timeout=max(1.0, seconds)
            )
        except TimeoutError:
            process.kill()
            await process.communicate()
            return CommandResult(
                exit_code=124,
                stdout="",
                stderr=f"command timed out after {seconds:.0f}s",
                text=f"command timed out after {seconds:.0f}s",
            )
        stdout = stdout_raw.decode("utf-8", errors="replace")
        stderr = stderr_raw.decode("utf-8", errors="replace")
        text = stdout + (("\n" + stderr) if stderr else "")
        return CommandResult(
            exit_code=process.returncode,
            stdout=stdout.rstrip("\n"),
            stderr=stderr.rstrip("\n"),
            text=text.rstrip("\n"),
        )

    async def is_healthy(self) -> bool:
        return (
            self._root.is_dir()
            and self._project_root.is_dir()
            and Path(self._settings.wsl_bwrap).is_file()
        )

    async def renew(self, timeout: timedelta) -> datetime:
        return datetime.now(UTC) + timeout

    async def renew_if_due(self) -> None:
        """WSL workspace has no TTL; keep the proxy-compatible interface."""

    async def write_file(self, path: str, content: str | bytes, *, mode: int | None = None) -> None:
        target = _native_io_path(self._physical(path))
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        if mode is not None:
            target.chmod(mode)

    async def read_bytes(self, path: str) -> bytes:
        return _native_io_path(self._physical(path)).read_bytes()

    async def read_file(self, path: str) -> str:
        return _native_io_path(self._physical(path)).read_text(encoding="utf-8")

    async def read_optional_file(self, path: str) -> str | None:
        try:
            return await self.read_file(path)
        except FileNotFoundError:
            return None

    async def list_dir(
        self, path: str, *, depth: int | None = None
    ) -> list[WslEntryInfo]:
        root = self._physical(path)
        if not root.is_dir():
            return []
        items: list[WslEntryInfo] = []
        for child in sorted(root.iterdir()):
            virtual = self._virtual(child)
            items.append(
                WslEntryInfo(
                    path=virtual,
                    is_dir=child.is_dir(),
                    size=0 if child.is_dir() else child.stat().st_size,
                )
            )
            if (depth is None or depth > 1) and child.is_dir():
                items.extend(
                    await self.list_dir(
                        virtual, depth=None if depth is None else depth - 1
                    )
                )
        return items

    async def search(self, path: str, pattern: str) -> list[WslEntryInfo]:
        root = self._physical(path)
        return [
            WslEntryInfo(
                path=self._virtual(item),
                is_dir=item.is_dir(),
                size=0 if item.is_dir() else item.stat().st_size,
            )
            for item in sorted(root.rglob(pattern))
        ]

    async def destroy(self) -> None:
        if self._root.is_dir():
            shutil.rmtree(_native_io_path(self._root))

    def _physical(self, virtual_path: str) -> Path:
        normalized = posixpath.normpath(virtual_path)
        project_prefix = posixpath.normpath(self._settings.sandbox_project_dir)
        if normalized == project_prefix or normalized.startswith(project_prefix + "/"):
            suffix = normalized[len(project_prefix) :].lstrip("/")
            candidate = (self._project_root / suffix).resolve()
            allowed = self._project_root.resolve()
            if candidate != allowed and allowed not in candidate.parents:
                raise ValueError(f"path escapes WSL sandbox: {virtual_path}")
            return candidate
        mappings = (
            (paths.SANDBOX_ROOT, self._root / paths.SANDBOX_ROOT.lstrip("/")),
            (self._home, self._root / "home"),
            ("/usr/local/sbin", self._root / "sbin"),
        )
        for prefix, physical_root in mappings:
            if virtual_path.startswith(prefix) and not (
                normalized == prefix or normalized.startswith(prefix + "/")
            ):
                raise ValueError(f"path escapes WSL sandbox: {virtual_path}")
            if normalized == prefix or normalized.startswith(prefix + "/"):
                suffix = normalized[len(prefix) :].lstrip("/")
                candidate = (physical_root / suffix).resolve()
                allowed = physical_root.resolve()
                if candidate != allowed and allowed not in candidate.parents:
                    raise ValueError(f"path escapes WSL sandbox: {virtual_path}")
                return candidate
        raise ValueError(f"unsupported WSL sandbox path: {virtual_path}")

    def _virtual(self, physical_path: Path) -> str:
        project_prefix = posixpath.normpath(self._settings.sandbox_project_dir)
        project_root = self._project_root.resolve()
        value = physical_path.resolve()
        if value == project_root:
            return project_prefix
        try:
            relative = value.relative_to(project_root).as_posix()
        except ValueError:
            pass
        else:
            return f"{project_prefix}/{relative}"
        for subdir, prefix in (
            ("ai_coding", "/ai_coding"),
            ("home", self._home),
            ("sbin", "/usr/local/sbin"),
        ):
            root = (self._root / subdir).resolve()
            value = physical_path.resolve()
            if value == root:
                return prefix
            try:
                relative = value.relative_to(root).as_posix()
            except ValueError:
                continue
            return f"{prefix}/{relative}"
        return str(physical_path)

    def _bwrap_command(self, *, command: str, cwd: str | None) -> list[str]:
        bwrap = self._settings.wsl_bwrap
        args = [
            bwrap,
            "--die-with-parent",
            "--new-session",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--hostname",
            "harness-sandbox",
        ]
        if not self._settings.wsl_allow_network:
            args.append("--unshare-net")
        system_roots = [
            path for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt")
            if Path(path).exists()
        ]
        for path in system_roots:
            args.extend(["--ro-bind", path, path])
        if self._settings.wsl_allow_network:
            # WSL often links /etc/resolv.conf to a file under /mnt/wsl.
            args.extend(_resolver_bind(Path("/etc/resolv.conf"), list(map(Path, system_roots))))
        args.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])
        args.extend(["--dir", "/home", "--dir", self._home])
        args.extend(["--bind", str(self._root / "home"), self._home])
        args.extend(["--dir", paths.SANDBOX_ROOT])
        sandbox_dir = self._root / paths.SANDBOX_ROOT.lstrip("/")
        authoring_name = paths.SKILL_CREATOR_DIR.rsplit("/", 1)[-1]
        (sandbox_dir / authoring_name).mkdir(parents=True, exist_ok=True)
        for name in (
            "policies",
            "skills",
            "maven",
            "output",
            "review",
            "tmp",
            ".secrets",
            ".m2",
            authoring_name,
        ):
            target = f"{paths.SANDBOX_ROOT}/{name}"
            source = sandbox_dir / name
            args.extend(["--dir", target])
            flag = "--ro-bind" if name in ("policies", "skills", "maven") else "--bind"
            args.extend([flag, str(source), target])
        project_target = self._settings.sandbox_project_dir
        args.extend(["--dir", project_target])
        args.extend(["--bind", str(self._project_root), project_target])
        args.extend(["--dir", "/usr/local/sbin"])
        args.extend(["--bind", str(self._root / "sbin"), "/usr/local/sbin"])
        args.extend(["--chdir", cwd or paths.SANDBOX_PROJECT_DIR])
        args.extend(["/bin/bash", "-lc", command])
        return args


class WslSandboxProvider:
    """Provision persistent per-session workspaces inside WSL2."""

    def __init__(self, settings: Settings, *, persistent_projects: bool = True) -> None:
        self._settings = settings
        self._root = Path(settings.wsl_root).expanduser().resolve()
        self._projects_root = (
            Path(settings.wsl_projects_root).expanduser().resolve()
            if settings.wsl_projects_root
            else self._root.parent / "projects"
        )
        self._persistent_projects = persistent_projects

    async def create(
        self,
        volumes: list[Any] | None = None,
        env: dict[str, str] | None = None,
        *,
        session_id: str | None = None,
        initialize: bool = True,
    ) -> WslSandboxClient:
        del volumes
        sid = session_id or self._session_id_from_env(env)
        client = self._client(sid)
        if initialize:
            await self.initialize(client, env=env or {})
        else:
            client.root.mkdir(parents=True, exist_ok=True)
        return client

    async def reconnect(
        self,
        sandbox_id: str,
        *,
        session_id: str | None = None,
        env: dict[str, str] | None = None,
        initialize: bool = True,
    ) -> WslSandboxClient | None:
        sid = session_id or sandbox_id.removeprefix("wsl:")
        client = self._client(sid)
        if not client.root.is_dir():
            return None
        if initialize:
            await self.initialize(client, env=env or {})
        return client

    def workspace_exists(self, workspace_id: str) -> bool:
        client = self._client(workspace_id)
        return client.project_root.is_dir() or (client.root / "ai_coding" / "project").is_dir()

    async def initialize(
        self, client: WslSandboxClient, *, env: dict[str, str] | None = None
    ) -> None:
        self._create_layout(client)
        self._install_assets(client)
        await client.run(
            "git config --global user.name "
            + shlex.quote(self._settings.sandbox_git_user_name)
            + " && git config --global user.email "
            + shlex.quote(self._settings.sandbox_git_user_email),
            envs=env,
        )
        command = self._settings.sandbox_setup_command.strip()
        if command:
            result = await client.run(command, envs=env)
            if not result.ok:
                raise RuntimeError(
                    f"sandbox setup failed: {result.stderr or result.text}"
                )

    async def install_runtime_assets(self, client: WslSandboxClient) -> None:
        self._install_scripts(client)

    async def destroy(self, client: WslSandboxClient) -> None:
        await client.destroy()

    async def terminate(self, sandbox_id: str) -> None:
        sid = sandbox_id.removeprefix("wsl:")
        root = (self._root / sid).resolve()
        if root != self._root and self._root in root.parents and root.is_dir():
            shutil.rmtree(_native_io_path(root))

    def _client(self, session_id: str) -> WslSandboxClient:
        if not session_id or "/" in session_id or session_id in (".", ".."):
            raise ValueError("invalid WSL sandbox session id")
        root = self._root / session_id
        project_root = (
            self._projects_root / session_id
            if self._persistent_projects else root / "ai_coding" / "project"
        )
        return WslSandboxClient(
            settings=self._settings,
            session_id=session_id,
            root=root,
            project_root=project_root,
        )

    def _create_layout(self, client: WslSandboxClient) -> None:
        root = client.root
        root.mkdir(parents=True, exist_ok=True)
        for name in ("home", "sbin"):
            (root / name).mkdir(parents=True, exist_ok=True)
        coding = root / "ai_coding"
        coding.mkdir(parents=True, exist_ok=True)
        for name in (
            "policies",
            "skills",
            "maven",
            "output",
            "review",
            "tmp",
            ".secrets",
            ".m2",
        ):
            (coding / name).mkdir(parents=True, exist_ok=True)
        legacy_project = coding / "project"
        project_root = client.project_root
        project_root.mkdir(parents=True, exist_ok=True)
        if project_root != legacy_project and legacy_project.is_dir():
            legacy_items = list(legacy_project.iterdir())
            project_items = list(project_root.iterdir())
            if legacy_items and not project_items:
                logger.info(
                    "迁移旧 WSL 项目目录到宿主机映射：%s -> %s",
                    legacy_project,
                    project_root,
                )
                shutil.copytree(
                    legacy_project,
                    project_root,
                    dirs_exist_ok=True,
                    symlinks=True,
                )
        os.chmod(root, 0o700)
        os.chmod(coding / ".secrets", 0o700)

    def _install_assets(self, client: WslSandboxClient) -> None:
        self._install_scripts(client)
        copies = (
            (self._settings.sandbox_local_skills_dir, client.root / "ai_coding" / "skills"),
            (
                self._settings.sandbox_local_policies_dir,
                client.root / "ai_coding" / "policies",
            ),
            (self._settings.sandbox_local_maven_dir, client.root / "ai_coding" / "maven"),
        )
        for raw_source, target in copies:
            source = _repo_path(raw_source)
            if not source.is_dir():
                raise RuntimeError(f"沙箱资产目录不存在：{source}")
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target)

        source = _repo_path(paths.SKILL_CREATOR_ASSETS)
        authoring = client._physical(paths.SKILL_CREATOR_DIR)
        (authoring / "references").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            source / paths.SKILL_CREATOR_INDEX_FILE, authoring / paths.SKILL_CREATOR_INDEX_FILE
        )
        shutil.copytree(source / "guides", authoring / "guides", dirs_exist_ok=True)

    def _install_scripts(self, client: WslSandboxClient) -> None:
        assets = _repo_path(self._settings.sandbox_assets_dir)
        targets = [self._settings.git_askpass_path]
        setup = self._settings.sandbox_setup_command.strip()
        if setup:
            targets.append(setup)
        for target in targets:
            destination = client._physical(target)
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = assets / Path(target).name
            if not source.is_file():
                raise RuntimeError(f"沙箱脚本缺失：{source}")
            content = source.read_text(encoding="utf-8").replace("\r\n", "\n")
            destination.write_text(content, encoding="utf-8", newline="\n")
            os.chmod(destination, 0o755)

    @staticmethod
    def _session_id_from_env(env: dict[str, str] | None) -> str:
        session_id = str((env or {}).get("HARNESS_SESSION_ID") or "").strip()
        if not session_id:
            raise ValueError("WSL sandbox create requires HARNESS_SESSION_ID")
        return session_id


def _repo_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else paths.ROOT_DIR / path
