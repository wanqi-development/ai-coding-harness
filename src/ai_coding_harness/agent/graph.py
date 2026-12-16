"""Build the main Deep Agent from its middleware and subagent specs."""

from __future__ import annotations

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.subagents import SubAgent
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.base import BaseStore

from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.observability.logging import MAIN_AGENT_NAME

# 关闭 deepagents 默认自动添加的 `general-purpose` 子智能体 —— 本项目固定「一主三从」。
# 以 provider 为 key 注册，覆盖所有 openai 兼容模型（DeepSeek / Kimi）。
#
# 顺带换掉上游的 `PatchToolCallsMiddleware`：它的判据（全历史 tool 响应 id 集合）会被
# 空 id 骗过，见 `middleware/tool_integrity.py` 的模块说明。本项目自带的
# `HistoryRepairMiddleware` 是它的超集 —— 判据更严，还认 None 与空串。
#
# 第三件：排掉上游自带的压缩中间件，换成仓库自己的那一份（`middleware/summarization.py`）——
# 上游工厂的 trigger / keep / trim_tokens_to_summarize 三个默认值都不合用，而且都没暴露成
# 参数；位置也得由我们定（要挂在剪裁的**内侧**，它才数得到「真要发出去的那一份」）。
# 排除是**按类精确匹配**的，所以我们那个子类实例不会被一起排掉。上游若改了这份装配，
# `_verify_excluded_middleware_coverage` 会在建 agent 时直接 ValueError —— 当场红，
# 不会静默变成「两份压缩同时挂着」。
register_harness_profile(
    "openai",
    HarnessProfile(
        general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
        excluded_middleware=frozenset({PatchToolCallsMiddleware, SummarizationMiddleware}),
    ),
)


def build_agent(
    *,
    model: BaseChatModel,
    backend: BackendProtocol,
    tools: list[BaseTool],
    store: BaseStore,
    checkpointer: BaseCheckpointSaver,
    system_prompt: str,
    middleware: list[AgentMiddleware],
    subagents: list[SubAgent] | None = None,
    skills: list[str] | None = None,
) -> CompiledStateGraph:
    """Compile the main agent with the ordered project middleware stack."""
    return create_deep_agent(
        model=model,
        context_schema=TurnContext,
        tools=tools,
        system_prompt=system_prompt,
        middleware=middleware,
        subagents=subagents,
        backend=backend,
        store=store,
        checkpointer=checkpointer,
        skills=skills,
        # The graph name becomes lc_agent_name in runtime logs and token accounting.
        name=MAIN_AGENT_NAME,
    )
