"""主智能体与子智能体共用的中间件接口。

SessionManager 为每个角色创建 MiddlewareContext，复用服务依赖。
assembly.get_middleware 按 profile.form 读取有序配置，依次调用 should_load 和 build。
配置中只保存类，各角色独立构建中间件实例。第三方中间件及已有工厂通过 adapters 接入。
单轮执行状态由 TurnContext 管理。
"""

from __future__ import annotations

from ai_coding_harness.agent.guard_state import (
    ABORT_REASON,
    LOOP_ABORT_MARKER,
    TurnStop,
)
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.context_inject import (
    now_stamp,
    work_task_block,
)
from ai_coding_harness.agent.middleware.delegation_gate import DelegationGateMiddleware
from ai_coding_harness.agent.middleware.fallback import (
    FALLBACK_LOG_TAG,
    FallbackMiddleware,
)
from ai_coding_harness.agent.middleware.guard import (
    LoopGuardMiddleware,
)
from ai_coding_harness.agent.middleware.memory import (
    MEMORY_BLOCK_TITLE,
    MemoryMiddleware,
    build_memory_middleware,
)
from ai_coding_harness.agent.middleware.read_guard import ReadGuardMiddleware
from ai_coding_harness.agent.middleware.reasoning_hygiene import (
    ReasoningHistoryMiddleware,
)
from ai_coding_harness.agent.middleware.redaction import (
    ModelRedactionMiddleware,
    RedactionMiddleware,
)
from ai_coding_harness.agent.middleware.stream_usage import (
    STREAM_USAGE_LOG_TAG,
    StreamUsageMiddleware,
)
from ai_coding_harness.agent.middleware.tool_integrity import (
    HistoryRepairMiddleware,
    ToolCallIdMiddleware,
)

from .logging import LoggingMiddleware

__all__ = [
    "ABORT_REASON",
    "FALLBACK_LOG_TAG",
    "LOOP_ABORT_MARKER",
    "MEMORY_BLOCK_TITLE",
    "STREAM_USAGE_LOG_TAG",
    "BoundaryMiddleware",
    "DelegationGateMiddleware",
    "FallbackMiddleware",
    "HistoryRepairMiddleware",
    "LoggingMiddleware",
    "LoopGuardMiddleware",
    "MemoryMiddleware",
    "ModelRedactionMiddleware",
    "ReadGuardMiddleware",
    "ReasoningHistoryMiddleware",
    "RedactionMiddleware",
    "StreamUsageMiddleware",
    "ToolCallIdMiddleware",
    "TurnStop",
    "build_memory_middleware",
    "now_stamp",
    "work_task_block",
]
