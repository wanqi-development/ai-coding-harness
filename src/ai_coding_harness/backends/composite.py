"""Build the hybrid composite backend: OpenSandbox default + StoreBackend 持久区。"""

from __future__ import annotations

from pathlib import PurePosixPath

from deepagents.backends import CompositeBackend, StoreBackend
from langgraph.store.base import BaseStore

from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend

# deepagents 的摘要中间件把两类「溢出产物」写在 ``{backend.artifacts_root}/…`` 下：
#   - ``/conversation_history/<thread_id>.md`` —— 被压缩掉的原始消息（每次压缩追加一节）；
#   - ``/large_tool_results/…`` —— ``ContextOverflowError`` 时过大的工具结果。
# 这两样以前都只落在沙箱里，而沙箱**会话结束就销毁、卷只挂 ``/ai_coding/project``**：
# 摘要消息里那句「完整历史已存到 <路径>，需要细节时可回看」在沙箱重建后是一句空话
# （2026-09-21 那次 `/conversation_history/…md` 404 就是这么来的 —— 它还被沙箱代理当成
# 「沙箱没了」触发了一次重建）。所以两条前缀都路由到 StoreBackend，与仓库记忆同一个
# 持久 store，沙箱换掉、进程重启都还在。
#
# 前缀必须与 deepagents 算出来的一致：它取 ``artifacts_root``（默认 ``"/"``）再拼
# ``"/conversation_history"`` / ``"/large_tool_results"``。构造 ``CompositeBackend`` 时
# 显式传 ``artifacts_root="/"`` 把这个契约钉在我们这一侧，`tests/test_composite_backend.py`
# 另有一条断言直接比对中间件实例上的两个前缀（上游改了默认值当场红）。
HISTORY_PREFIX = "/conversation_history/"
LARGE_TOOL_RESULTS_PREFIX = "/large_tool_results/"

# Shared memory is only available through the authorized repository service.
MEMORIES_NAMESPACE: tuple[str, ...] = ("memories",)


def memory_path(
    platform: str, owner: str, repo: str, prefix: str = "/memories/"
) -> str:
    """仓库记忆主索引在模型和面板中显示的逻辑路径。"""
    return f"{memory_root(platform, owner, repo, prefix)}/index.md"


def memory_root(
    platform: str, owner: str, repo: str, prefix: str = "/memories/"
) -> str:
    """仓库记忆详情目录；主索引仍是 ``memory_path`` 那份文件。"""
    return f"{prefix.rstrip('/')}/{platform.strip().lower()}/{owner}/{repo}"


def memory_document_path(
    platform: str,
    owner: str,
    repo: str,
    relative_path: str,
    prefix: str = "/memories/",
) -> str:
    """仓库记忆子文档的逻辑路径；拒绝绝对路径与 ``..``。"""
    part = PurePosixPath(str(relative_path).strip().replace("\\", "/"))
    if not part.parts or part.is_absolute() or ".." in part.parts:
        raise ValueError("仓库记忆子文档路径必须是安全的相对路径")
    return f"{memory_root(platform, owner, repo, prefix)}/{part.as_posix()}"


def memory_store_key(
    platform: str, owner: str, repo: str, prefix: str = "/memories/"
) -> str:
    """Store 键沿用去掉逻辑前缀的路径，与发布回执一致。"""
    return memory_path(platform, owner, repo, prefix).removeprefix(prefix.rstrip("/"))


def memory_root_store_key(
    platform: str, owner: str, repo: str, prefix: str = "/memories/"
) -> str:
    return memory_root(platform, owner, repo, prefix).removeprefix(
        prefix.rstrip("/")
    )


def memory_document_store_key(
    platform: str,
    owner: str,
    repo: str,
    relative_path: str,
    prefix: str = "/memories/",
) -> str:
    """子文档在 StoreBackend 里的实际 key（已剥掉路由前缀）。"""
    return memory_document_path(
        platform, owner, repo, relative_path, prefix
    ).removeprefix(prefix.rstrip("/"))


def build_composite_backend(
    sandbox_backend: OpenSandboxBackend,
    store: BaseStore,
) -> CompositeBackend:
    """Expose conversation artifacts only. Generic file tools must not bypass memory authorization."""
    history = StoreBackend(store=store, namespace=lambda rt: ("conversation_history",))
    large_results = StoreBackend(store=store, namespace=lambda rt: ("large_tool_results",))
    return CompositeBackend(
        default=sandbox_backend,
        routes={
            HISTORY_PREFIX: history,
            LARGE_TOOL_RESULTS_PREFIX: large_results,
        },
        artifacts_root="/",
    )
