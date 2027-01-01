"""沙箱工作区卷构造 —— 按部署环境选择卷后端。

- ``pvc``   ：本地 Docker 命名卷（单机）或 K8s PVC（集群，配 RWX）
- ``host``  ：宿主机 / NFS 共享路径挂载（Docker 集群）
- ``ossfs`` ：阿里云 OSS（对象存储）
- 业务工作区必须使用持久卷
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

from opensandbox.models.sandboxes import OSSFS, PVC, Host, Volume

from ai_coding_harness.config import Settings
from ai_coding_harness.constants.paths import SANDBOX_PROJECT_DIR


def _access_modes(raw: str) -> list[str] | None:
    modes = [m.strip() for m in raw.split(",") if m.strip()]
    return modes or None


def workspace_volume_name(settings: Settings, session_id: str) -> str:
    """会话工作区卷名（各后端统一用它作为标识）。"""
    return f"{settings.sandbox_volume_prefix}-{session_id}"


def _cache_volume_name(prefix: str, *, shared: bool, session_id: str) -> str:
    """依赖缓存的卷名。

    **默认跨会话共享一个卷**（``*_CACHE_SHARED=true``）：依赖包与具体会话无关，
    共享之后第二个、第三个会话一上来就是热的 —— 这正是「每次构建都要重新下依赖」的解药。
    代价是要求存储支持多机同时挂（Docker 单机没问题；K8s 要么 RWX，要么把它设成 false）。
    ``shared=false`` 时按会话各挂一个：独占、无并发写，但新会话冷启动。
    """
    return prefix if shared else f"{prefix}-{session_id}"


def maven_cache_volume_name(settings: Settings, session_id: str) -> str:
    """Maven 本地仓库的缓存卷名。"""
    return _cache_volume_name(
        settings.sandbox_maven_cache_prefix,
        shared=settings.sandbox_maven_cache_shared,
        session_id=session_id,
    )


def _build_volume(
    settings: Settings, *, name: str, volume_name: str, mount_path: str
) -> Volume:
    """按 ``sandbox_volume_backend`` 造一个卷（工作区与 Maven 缓存共用一个实现）。"""
    backend = settings.sandbox_volume_backend.strip().lower()

    if backend == "pvc":
        return Volume(
            name=name,
            pvc=PVC(
                claim_name=volume_name,
                create_if_not_exists=True,
                delete_on_sandbox_termination=settings.sandbox_volume_delete_on_termination,
                storage_class=settings.sandbox_volume_storage_class or None,
                storage=settings.sandbox_volume_storage or None,
                access_modes=_access_modes(settings.sandbox_volume_access_modes),
            ),
            mount_path=mount_path,
        )

    if backend == "host":
        root = settings.sandbox_volume_host_path.rstrip("/")
        if not root:
            raise ValueError("sandbox_volume_backend=host 需配置 SANDBOX_VOLUME_HOST_PATH")
        return Volume(
            name=name,
            host=Host(path=f"{root}/{volume_name}"),
            mount_path=mount_path,
        )

    if backend == "ossfs":
        if not (settings.sandbox_oss_bucket and settings.sandbox_oss_endpoint):
            raise ValueError(
                "sandbox_volume_backend=ossfs 需配置 SANDBOX_OSS_BUCKET / SANDBOX_OSS_ENDPOINT"
            )
        return Volume(
            name=name,
            ossfs=OSSFS(
                bucket=settings.sandbox_oss_bucket,
                endpoint=settings.sandbox_oss_endpoint,
                version=settings.sandbox_oss_version,
                access_key_id=settings.sandbox_oss_access_key_id or None,
                access_key_secret=settings.sandbox_oss_access_key_secret or None,
            ),
            mount_path=mount_path,
            sub_path=volume_name,
        )

    raise ValueError(
        f"未知的 sandbox_volume_backend：{settings.sandbox_volume_backend!r}（应为 pvc / host / ossfs）"
    )


def build_workspace_volume(settings: Settings, session_id: str) -> Volume:
    if not session_id or not settings.sandbox_volume_enabled or settings.sandbox_volume_backend.strip().lower() == "none":
        raise ValueError("业务工作区必须启用持久化卷")
    if settings.sandbox_project_dir != SANDBOX_PROJECT_DIR or settings.sandbox_volume_delete_on_termination:
        raise ValueError("工作区必须持久挂载到 /ai_coding/project 并在沙箱销毁后保留")
    return _build_volume(
        settings,
        name="workspace",
        volume_name=workspace_volume_name(settings, session_id),
        mount_path=settings.sandbox_project_dir,
    )


def build_maven_cache_volume(settings: Settings, session_id: str) -> Volume | None:
    """Maven 本地仓库的缓存卷（挂到 ``/ai_coding/.m2``，即 settings.xml 里的 localRepository 父目录）。

    不启用（``SANDBOX_MAVEN_CACHE_ENABLED=false``）或后端是 ``none`` 时返回 ``None``：
    此时 ``/ai_coding/.m2/repository`` 只是个容器内目录，本地仓库随容器一起没。
    """
    if not settings.sandbox_maven_cache_enabled:
        return None
    if settings.sandbox_volume_backend.strip().lower() == "none":
        return None
    return _build_volume(
        settings,
        name="maven-cache",
        volume_name=maven_cache_volume_name(settings, session_id),
        mount_path=settings.sandbox_maven_cache_mount_path,
    )




class WorkspaceMountError(RuntimeError):
    """A reachable sandbox must not fall back to a different workspace."""


async def verify_workspace_mount(client, settings: Settings, workspace_id: str, *, creating: bool) -> None:
    """Verify a dedicated writable Linux mount and its persistent workspace identity."""
    volume = build_workspace_volume(settings, workspace_id)
    # Never include storage credentials in the marker or the shell command.
    if volume.pvc:
        source = ("pvc", volume.pvc.claim_name)
    elif volume.host:
        source = ("host", volume.host.path)
    else:
        source = ("ossfs", volume.ossfs.endpoint, volume.ossfs.bucket, volume.sub_path)
    identity = hashlib.sha256(repr((workspace_id, source)).encode()).hexdigest()
    root = SANDBOX_PROJECT_DIR
    try:
        result = await client.run("cat /proc/self/mountinfo", timeout=timedelta(seconds=10))
        records = [line.split() for line in result.stdout.splitlines()]
        if any(len(fields) > 4 and fields[4].startswith(root + "/") for fields in records):
            raise WorkspaceMountError("工作区下存在覆盖持久卷的独立挂载")
        mounts = [fields for fields in records if fields[4:5] == [root]]
        if not result.ok or len(mounts) != 1:
            raise WorkspaceMountError("工作区缺少唯一的独立挂载点")
        mount = mounts[0]
        # Docker exposes its volume name in the bind root. Kubernetes may expose only "/".
        docker_volume = "/volumes/" in mount[3] and mount[3].endswith("/_data")
        if volume.pvc and docker_volume and mount[3].split("/")[-2] != volume.pvc.claim_name:
            raise WorkspaceMountError("Docker 实际挂载卷与请求不一致")
        if "rw" not in mount[5].split(",") or mount[mount.index("-") + 1] in {
            "tmpfs", "ramfs", "overlay", "rootfs",
        }:
            raise WorkspaceMountError("工作区未挂载可写持久卷")
        # Only a fresh provider creation with a verified volume request may claim an unmarked mount.
        marker = f"{root}/.harness-workspace-id"
        command = f"set -eu\n[ ! -L {root} ]\n[ -d {root} ]\n[ ! -L {marker} ]\n"
        if creating:
            command += f'if [ ! -e {marker} ]; then (set -C; echo {identity} > {marker}); fi\n'
        command += f'[ -f {marker} ] && [ "$(cat {marker})" = {identity} ]'
        checked = await client.run(command, timeout=timedelta(seconds=10))
        if not checked.ok:
            raise WorkspaceMountError("工作区卷标识缺失或与当前工作区不一致")
    except WorkspaceMountError:
        raise
    except Exception as exc:
        raise WorkspaceMountError("无法核验工作区持久卷") from exc
