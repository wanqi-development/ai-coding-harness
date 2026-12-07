"""WSL local sandbox path mapping and bubblewrap command construction."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.sandbox.factory import build_sandbox_provider
from ai_coding_harness.sandbox.wsl import WslSandboxClient, WslSandboxProvider, _resolver_bind


def _settings(
    tmp_path: Path,
    *,
    network: bool = True,
    projects_root: Path | None = None,
) -> Settings:
    return Settings(
        _env_file=None,
        deployment_mode="standalone",
        sqlite_path=str(tmp_path / "harness.sqlite3"),
        sandbox_provider="wsl",
        wsl_root=str(tmp_path / "sessions"),
        wsl_projects_root=str(projects_root or ""),
        wsl_allow_network=network,
    )


def test_factory_selects_wsl_provider(tmp_path: Path) -> None:
    provider = build_sandbox_provider(_settings(tmp_path))

    assert isinstance(provider, WslSandboxProvider)


async def test_wsl_installs_authoring_assets_on_create_and_reconnect(tmp_path, monkeypatch):
    monkeypatch.setattr(
        WslSandboxClient, "run", AsyncMock(return_value=SimpleNamespace(ok=True)),
    )
    provider = WslSandboxProvider(_settings(tmp_path))
    sandbox = await provider.create(session_id="owner")
    root = "/ai_coding/skill-creator"
    assert "试跑用例" in await sandbox.read_file(f"{root}/INDEX.md")
    core = await sandbox.read_file(f"{root}/guides/core.md")
    await sandbox.write_file(f"{root}/guides/core.md", "old")
    await sandbox.write_file(f"{root}/drafts/owner/example/SKILL.md", "keep")

    reconnected = await provider.reconnect(sandbox.id, session_id="owner")

    assert reconnected is not None
    assert await reconnected.read_file(f"{root}/guides/core.md") == core
    assert await reconnected.read_file(f"{root}/drafts/owner/example/SKILL.md") == "keep"


async def test_wsl_run_configures_git_askpass_without_inheriting_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, network=False)
    client = WslSandboxClient(settings=settings, session_id="s1", root=tmp_path)
    spawn = AsyncMock(
        return_value=SimpleNamespace(
            communicate=AsyncMock(return_value=(b"", b"")),
            returncode=0,
        )
    )
    monkeypatch.setattr("ai_coding_harness.sandbox.wsl.asyncio.create_subprocess_exec", spawn)
    monkeypatch.setenv(settings.sandbox_git_token_env, "host-only-test-token")

    await client.run("git ls-remote origin")

    env = spawn.call_args.kwargs["env"]
    assert env["GIT_ASKPASS"] == settings.git_askpass_path
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert settings.sandbox_git_token_env not in env


async def test_wsl_client_maps_files_without_leaving_session_root(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    root = tmp_path / "sessions" / "s1"
    client = WslSandboxClient(settings=settings, session_id="s1", root=root)
    root.mkdir(parents=True)

    await client.write_file("/ai_coding/project/demo.py", "print(1)\n")
    await client.write_file("/ai_coding/project/asset.bin", b"\x00\x01\x02")
    await client.write_file("/usr/local/sbin/git-askpass", "#!/bin/sh\n")

    assert await client.read_file("/ai_coding/project/demo.py") == "print(1)\n"
    assert (root / "ai_coding" / "project" / "demo.py").is_file()
    assert (root / "ai_coding" / "project" / "asset.bin").read_bytes() == b"\x00\x01\x02"
    assert (root / "sbin" / "git-askpass").is_file()
    with pytest.raises(ValueError, match="escapes"):
        await client.write_file("/ai_coding/../escape", "bad")
    with pytest.raises(ValueError, match="unsupported"):
        await client.write_file("/etc/passwd", "bad")


def test_bwrap_command_mounts_session_rw_and_assets_ro(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    root = tmp_path / "sessions" / "s1"
    client = WslSandboxClient(settings=settings, session_id="s1", root=root)

    args = client._bwrap_command(command="python demo.py", cwd=None)
    command = " ".join(args)

    assert "--unshare-pid" in args
    assert "--unshare-net" not in args
    assert f"--bind {root / 'ai_coding' / 'project'} /ai_coding/project" in command
    assert f"--ro-bind {root / 'ai_coding' / 'policies'} /ai_coding/policies" in command
    assert "/ai_coding/project" in args
    assert args[-3:] == ["/bin/bash", "-lc", "python demo.py"]


async def test_wsl_project_maps_to_the_host_runtime_directory(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "ai-coding-harness-runtime" / "projects"
    settings = _settings(tmp_path, projects_root=projects)
    root = tmp_path / "sessions" / "s1"
    project_root = projects / "s1"
    client = WslSandboxClient(
        settings=settings,
        session_id="s1",
        root=root,
        project_root=project_root,
    )

    await client.write_file("/ai_coding/project/demo.py", "print(1)\n")
    await client.write_file("/ai_coding/project/nested/app.py", "print(2)\n")

    assert (project_root / "demo.py").read_text(encoding="utf-8") == "print(1)\n"
    assert (project_root / "nested" / "app.py").is_file()
    assert not (root / "ai_coding" / "project" / "demo.py").exists()
    assert client._virtual(project_root / "nested" / "app.py") == (
        "/ai_coding/project/nested/app.py"
    )
    command = " ".join(client._bwrap_command(command="true", cwd=None))
    assert f"--bind {project_root} /ai_coding/project" in command


def test_persistent_workspace_exists_after_runtime_directory_is_lost(tmp_path: Path) -> None:
    provider = WslSandboxProvider(_settings(tmp_path))
    worktree = tmp_path / "projects" / "s1"
    worktree.mkdir(parents=True)
    (worktree / "uncommitted.txt").write_text("keep this change", encoding="utf-8")
    client = provider._client("s1")

    assert not client.root.exists()
    assert client.project_root == worktree
    assert provider.workspace_exists("s1")
    provider._create_layout(client)
    assert (client.project_root / "uncommitted.txt").read_text(encoding="utf-8") == "keep this change"


def test_provider_migrates_legacy_project_once(tmp_path: Path) -> None:
    projects = tmp_path / "ai-coding-harness-runtime" / "projects"
    provider = WslSandboxProvider(_settings(tmp_path, projects_root=projects))
    client = provider._client("s1")
    legacy = client.root / "ai_coding" / "project"
    legacy.mkdir(parents=True)
    (legacy / "legacy.py").write_text("print('legacy')\n", encoding="utf-8")

    provider._create_layout(client)

    assert client.project_root == projects.resolve() / "s1"
    assert (client.project_root / "legacy.py").read_text(encoding="utf-8") == (
        "print('legacy')\n"
    )
    assert not (client.root / "ai_coding" / "project").samefile(client.project_root)


@pytest.mark.skipif(os.name == "nt", reason="resolver symlinks are exercised on WSL/Linux")
def test_wsl_mounts_only_the_resolver_file_outside_existing_mounts(tmp_path: Path) -> None:
    etc = tmp_path / "etc"
    etc.mkdir()
    wsl = tmp_path / "mnt" / "wsl"
    wsl.mkdir(parents=True)
    target = wsl / "resolv.conf"
    target.write_text("nameserver 10.255.255.254\n", encoding="utf-8")
    resolver = etc / "resolv.conf"
    resolver.symlink_to("../mnt/wsl/resolv.conf")

    assert _resolver_bind(resolver, [etc]) == ["--ro-bind", str(target), str(target)]
    assert _resolver_bind(resolver, [etc, wsl]) == []
    target.unlink()
    assert _resolver_bind(resolver, [etc]) == []


def test_bwrap_can_disable_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_resolver_bind(*args):
        pytest.fail("a network-disabled sandbox must not mount the resolver")

    monkeypatch.setattr(
        "ai_coding_harness.sandbox.wsl._resolver_bind", unexpected_resolver_bind
    )
    client = WslSandboxClient(
        settings=_settings(tmp_path, network=False),
        session_id="s1",
        root=tmp_path / "sessions" / "s1",
    )

    assert "--unshare-net" in client._bwrap_command(command="true", cwd=None)


def test_script_assets_are_normalized_to_lf(tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "git-askpass").write_bytes(b"#!/bin/sh\r\necho ok\r\n")
    (assets / "setup.sh").write_bytes(b"#!/bin/sh\r\nexit 0\r\n")
    settings = _settings(tmp_path).model_copy(
        update={
            "sandbox_assets_dir": str(assets),
            "sandbox_setup_command": "/usr/local/sbin/setup.sh",
        }
    )
    provider = WslSandboxProvider(settings)
    root = tmp_path / "sessions" / "s1"
    client = WslSandboxClient(settings=settings, session_id="s1", root=root)
    provider._install_scripts(client)

    askpass = root / "sbin" / "git-askpass"
    setup = root / "sbin" / "setup.sh"
    assert b"\r\n" not in askpass.read_bytes()
    assert b"\r\n" not in setup.read_bytes()
    if os.name == "posix":
        assert askpass.stat().st_mode & 0o111
        assert setup.stat().st_mode & 0o111

