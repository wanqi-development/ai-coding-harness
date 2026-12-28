"""沙箱卷的构造：工作区卷（挂 project）与**依赖缓存卷**（Maven）。

Maven 那条是 2026-09-25 加的：本地仓库放在卷上才活得过容器重建；默认跨会话共享一个卷，
这样「每次构建都要重新下依赖」最多只发生在第一次。这里只验卷名与挂载点，不连真存储。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.sandbox.volumes import (
    build_maven_cache_volume,
    build_workspace_volume,
    maven_cache_volume_name,
    verify_workspace_mount,
    workspace_volume_name,
)


def test_the_workspace_volume_still_mounts_the_project_dir() -> None:
    volume = build_workspace_volume(Settings(), "pub-1")

    assert volume is not None
    assert volume.mount_path == "/ai_coding/project"
    assert volume.pvc.claim_name == workspace_volume_name(Settings(), "pub-1")


def test_the_maven_cache_is_shared_across_sessions_by_default() -> None:
    """默认共享：依赖包与会话无关，第二个会话一上来就该是热的。"""
    settings = Settings()

    assert maven_cache_volume_name(settings, "pub-1") == "ai-coding-m2"
    assert maven_cache_volume_name(settings, "pub-2") == "ai-coding-m2"

    volume = build_maven_cache_volume(settings, "pub-1")
    assert volume is not None
    assert volume.mount_path == "/ai_coding/.m2", "与 settings.xml 里的 localRepository 对齐"
    assert volume.pvc.claim_name == "ai-coding-m2"


def test_a_per_session_cache_is_available_when_sharing_is_off() -> None:
    """共享要求存储支持多机同时挂；不支持就退化成按会话各挂一个（代价：新会话冷启动）。"""
    settings = Settings(sandbox_maven_cache_shared=False)

    assert maven_cache_volume_name(settings, "pub-1") == "ai-coding-m2-pub-1"
    volume = build_maven_cache_volume(settings, "pub-1")
    assert volume is not None and volume.pvc.claim_name == "ai-coding-m2-pub-1"


def test_the_cache_can_be_turned_off() -> None:
    assert build_maven_cache_volume(Settings(sandbox_maven_cache_enabled=False), "pub-1") is None


@pytest.mark.parametrize("options", [
    {"sandbox_volume_backend": "none"}, {"sandbox_volume_enabled": False},
    {"sandbox_volume_delete_on_termination": True}, {"sandbox_project_dir": "/tmp/project"},
])
def test_business_workspace_requires_persistence(options):
    with pytest.raises(ValueError):
        build_workspace_volume(Settings(_env_file=None, **options), "ws")


@pytest.mark.parametrize("mount", [
    "", "1 0 8:1 / / rw - ext4 /dev/sda rw",
    "1 0 8:1 /var/lib/docker/volumes/other/_data /ai_coding/project rw - ext4 /dev/sda rw",
    "1 0 8:1 / /ai_coding/project rw - ext4 /dev/sda rw\n2 1 0:2 / /ai_coding/project/tasks rw - tmpfs tmpfs rw",
    "1 0 8:1 / /ai_coding/project ro - ext4 /dev/sda ro",
    "1 0 8:1 / /ai_coding/project rw - tmpfs tmpfs rw",
])
async def test_plain_directory_or_unusable_mount_is_rejected(mount):
    client = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout=mount)))
    with pytest.raises(RuntimeError):
        await verify_workspace_mount(client, Settings(), "ws", creating=True)
    assert client.run.await_count == 1


async def test_reconnect_requires_existing_matching_marker():
    client = SimpleNamespace(run=AsyncMock(side_effect=[
        SimpleNamespace(ok=True, stdout="1 0 8:1 / /ai_coding/project rw - ext4 /dev/sda rw"),
        SimpleNamespace(ok=False),
    ]))
    with pytest.raises(RuntimeError):
        await verify_workspace_mount(client, Settings(), "ws", creating=False)
    assert ">" not in client.run.await_args.args[0]


@pytest.mark.parametrize("options", [
    {}, {"sandbox_volume_backend": "host", "sandbox_volume_host_path": "/data"},
    {"sandbox_volume_backend": "ossfs", "sandbox_oss_endpoint": "endpoint", "sandbox_oss_bucket": "bucket",
     "sandbox_oss_access_key_id": "fixture", "sandbox_oss_access_key_secret": "fixture"},
])
async def test_create_and_reconnect_check_same_workspace_identity(options):
    import re

    settings = Settings(_env_file=None, **options)
    mount = "1 0 8:1 / /ai_coding/project rw - ext4 /dev/sda rw"
    client = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout=mount)))
    for key, creating in (("ws", True), ("ws", False), ("other", False)):
        await verify_workspace_mount(client, settings, key, creating=creating)
    commands = [call.args[0] for call in client.run.await_args_list[1::2]]
    marker = re.search(r"[a-f0-9]{64}", commands[0])[0]
    assert marker in commands[1] and marker not in commands[2]


async def test_provider_rejects_wrong_volume_before_creation(monkeypatch):
    from ai_coding_harness.sandbox.provider import Sandbox, SandboxProvider

    create = AsyncMock()
    monkeypatch.setattr(Sandbox, "create", create)
    settings = Settings(_env_file=None)
    with pytest.raises(RuntimeError, match="工作区卷"):
        await SandboxProvider(settings).create([build_workspace_volume(settings, "other")], session_id="ws")
    create.assert_not_awaited()


async def test_wrong_reconnect_is_not_treated_as_missing_sandbox(monkeypatch):
    from ai_coding_harness.sandbox import provider

    client = SimpleNamespace(close=AsyncMock(), run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout="")))
    monkeypatch.setattr(provider.Sandbox, "connect", AsyncMock())
    monkeypatch.setattr(provider, "SandboxClient", lambda _: client)
    instance = provider.SandboxProvider(Settings(_env_file=None))
    monkeypatch.setattr(instance, "initialize", AsyncMock())
    with pytest.raises(RuntimeError, match="挂载点"):
        await instance.reconnect("sandbox", env={"HARNESS_SESSION_ID": "ws"})
    client.close.assert_awaited_once()
    instance.initialize.assert_not_awaited()


async def test_marker_survives_rebuild_and_cannot_be_reassigned(tmp_path):
    import asyncio
    import shutil
    import subprocess
    from pathlib import Path

    from tests.git_repo import GIT

    git_shell = Path(GIT or ".").resolve().parent.parent / "bin" / "sh.exe"
    shell = str(git_shell) if git_shell.is_file() else shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required")

    async def run(script, **kwargs):
        if script == "cat /proc/self/mountinfo":
            return SimpleNamespace(ok=True, stdout="1 0 8:1 / /ai_coding/project rw - ext4 /dev/sda rw")
        result = await asyncio.to_thread(
            subprocess.run, [shell, "-c", script.replace("/ai_coding/project", ".")], cwd=tmp_path, check=False,
        )
        return SimpleNamespace(ok=result.returncode == 0)

    settings = Settings(_env_file=None)
    client = SimpleNamespace(run=run)
    for creating in (True, False, True):
        await verify_workspace_mount(client, settings, "ws", creating=creating)
    for creating in (False, True):
        with pytest.raises(RuntimeError, match="卷标识"):
            await verify_workspace_mount(client, settings, "other", creating=creating)
    await verify_workspace_mount(client, settings, "ws", creating=False)


async def test_skipping_setup_does_not_disable_workspace_protection(monkeypatch):
    from ai_coding_harness.sandbox.factory import build_sandbox_provider
    from ai_coding_harness.sandbox.provider import Sandbox

    settings = Settings(_env_file=None)
    create = AsyncMock()
    monkeypatch.setattr(Sandbox, "create", create)
    with pytest.raises(RuntimeError, match="工作区卷"):
        await build_sandbox_provider(settings).create(session_id="ws", initialize=False)
    create.assert_not_awaited()
    isolated = build_sandbox_provider(settings, persistent_projects=False)
    await isolated.create(session_id="skill-script", initialize=False)
    create.assert_awaited_once()
