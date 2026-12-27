"""Runtime context injection: task facts only, never an abstract intent label."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from langchain.agents.middleware import AgentMiddleware
from langchain.tools import ToolRuntime, tool
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.middleware.context_inject import (
    clarification_block,
    work_task_block,
)
from ai_coding_harness.agent.turn_context import TurnContext, current_task
from tests.agent_middleware import graph_middleware

_SYSTEM_PROMPT = "SYS-PROMPT-哨兵"


class _Recorder(BaseChatModel):
    """Minimal fake model that records what the middleware actually sent."""

    seen: list[list[BaseMessage]] = Field(default_factory=list)

    def _get_ls_params(self, **kwargs: object) -> dict[str, str]:
        return {"ls_provider": "openai"}

    @property
    def _llm_type(self) -> str:
        return "recorder"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _Recorder:
        return self

    def _generate(
        self, messages, stop=None, run_manager=None, **kwargs
    ) -> ChatResult:
        self.seen.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="好"))])


def _first_system_text(model: _Recorder) -> str:
    assert model.seen, "模型没被调用"
    first = model.seen[0][0]
    assert first.type == "system", f"首条不是 system 消息：{first.type}"
    return first.text


async def _run(
    *,
    intent: str = "coding",
    context: TurnContext | None = None,
    store=None,
    clarification: dict[str, Any] | None = None,
) -> _Recorder:
    model = _Recorder()
    agent = build_agent(
        model=model,
        backend=None,  # type: ignore[arg-type]
        tools=[],
        store=store,
        checkpointer=None,
        system_prompt=_SYSTEM_PROMPT,
        middleware=graph_middleware("main", model, intent=intent),
        subagents=None,
    )
    configurable: dict[str, Any] = {
        # Kept in configurable for run bookkeeping, but it must not reach the prompt.
        "intent": "coding",
    }
    if clarification is not None:
        configurable["clarification"] = clarification
    await agent.ainvoke(
        {"messages": [{"role": "user", "content": "帮我做点什么"}]},
        config={"configurable": configurable}, context=context,
    )
    return model


@pytest.mark.parametrize("mode", ["guess", "no_args", "already_loaded", "empty", "valid"])
async def test_preference_loop_is_bounded_across_changing_keys(mode):
    from langgraph.store.memory import InMemoryStore

    from ai_coding_harness.agent.guard_state import TurnStop
    from ai_coding_harness.backends.user_preferences import UserPreferenceStore
    from ai_coding_harness.config import Settings
    from ai_coding_harness.tools.user_preferences import build_user_preference_tools
    from tests.turn_context import turn_context

    class Reader(_Recorder):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            i = len(self.seen)
            if i >= 6:
                return super()._generate(messages)
            self.seen.append(list(messages))
            keys = {"guess": f"git.guess_{i}", "valid": f"git.rule_{i + 4}", "already_loaded": "git.rule_0", "empty": ""}
            call = {"name": "get_user_preferences", "id": f"read-{i}",
                    "args": {} if mode == "no_args" else {"key": keys[mode]}}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    model = Reader()
    store = InMemoryStore()
    prefs = UserPreferenceStore(store, 1)
    for i in range(10):
        await prefs.save(f"git.rule_{i}", str(i) * 400)
    context = turn_context(session=SimpleNamespace(user_id=1, repo=None))
    agent = build_agent(
        model=model, backend=None, tools=build_user_preference_tools(prefs), store=store,
        checkpointer=None, system_prompt=_SYSTEM_PROMPT, subagents=None,
        middleware=graph_middleware("main", model, intent="qa", settings=Settings(_env_file=None, loop_guard_repeats=3)),
    )
    run = agent.ainvoke({"messages": [{"role": "user", "content": "查看偏好"}]},
                        config={"recursion_limit": 100}, context=context)
    if mode == "valid":
        await run
        assert len(model.seen) == 7
        assert "未加载的 key:\n（无）" in model.seen[-1][0].text
        assert "4" * 400 in model.seen[1][-1].text
    else:
        with pytest.raises(TurnStop) as stop:
            await run
        assert stop.value.extra["repeats"] == len(model.seen) == 4
        assert stop.value.extra["reason"] == "no_new_preference"
        assert "无效偏好查询" in stop.value.marker
        assert "停止查询" in model.seen[-1][-1].text


class TestPromptContextMiddleware:
    async def test_intent_label_is_not_injected(self) -> None:
        text = _first_system_text(await _run())

        assert _SYSTEM_PROMPT in text
        assert "本轮意图" not in text
        assert "coding（编码实施）" not in text

    async def test_no_time_block_is_injected(self) -> None:
        text = _first_system_text(await _run())

        assert "## 当前时间" not in text

    async def test_user_preferences_are_present_only_for_the_current_turn(self) -> None:
        from types import SimpleNamespace

        from langgraph.store.memory import InMemoryStore

        from ai_coding_harness.backends.user_preferences import UserPreferenceStore
        from tests.turn_context import turn_context

        store = InMemoryStore()
        await UserPreferenceStore(store, 1).save("git.branch", "功能分支用 feature/ 前缀。")
        context = turn_context(session=SimpleNamespace(user_id=1, repo=None))
        text = _first_system_text(await _run(context=context, store=store))

        assert "当轮用户明确要求优先" in text
        assert "git.branch:\n功能分支用 feature/ 前缀。" in text
        assert "未加载的 key:\n（无）" in text
        assert "禁止猜测" in text and "完整正文" in text
        assert "用户长期偏好" not in _first_system_text(await _run())

    async def test_active_work_task_facts_are_injected(self) -> None:
        from ai_coding_harness.session.task_context import TaskContext
        from tests.turn_context import turn_context

        context = turn_context(
            session=SimpleNamespace(repo=None),
            task=TaskContext(1, 1, "/repo", task_id=7, branch="feat/model-adapter", base_ref="main"),
            details={
                "task_id": 7,
                "status": "active",
                "current_summary": "实现模型协议适配",
                "requirement_summary": "接入新模型",
                "branch": "feat/model-adapter",
                "base_ref": "main",
                "latest_commit_sha": "a" * 40,
                "latest_head_sha": "a" * 40,
                "pull_request_id": None,
                "submissions": [],
            }
        )

        text = _first_system_text(await _run(context=context))

        assert "## 当前工作区" in text
        assert '"task_id": 7' in text
        assert "feat/model-adapter" in text
        assert "实现模型协议适配" in text

    async def test_qa_handoff_omits_coding_task_but_keeps_clarification(self) -> None:
        from ai_coding_harness.session.task_context import TaskContext
        from tests.turn_context import turn_context

        context = turn_context(session=SimpleNamespace(repo=None), task=TaskContext(1, 1, "/repo", task_id=7, branch="feat/model-adapter"))
        context.plan.confirmed_plan_id = 84
        text = _first_system_text(await _run(intent="qa", context=context, clarification={"reason": "核对"}))
        assert "feat/model-adapter" not in text
        assert "本轮已确认实施方案" not in text
        assert "本轮核对用户意图" in text
        assert context.task.task_id == 7 and context.plan.confirmed_plan_id == 84

    async def test_clarification_still_injects_the_ask_block(self) -> None:
        text = _first_system_text(await _run(clarification={"reason": "结合会话判断"}))
        assert "本轮核对用户意图" in text
        assert "直接使用 handoffTask" in text
        assert "仍无法区分用户意图时才提问" in text


def test_work_task_block_contains_cumulative_summary_and_submissions() -> None:
    text = work_task_block(
        {
            "task_id": 9,
            "status": "pr_open",
            "current_summary": "累计改动：接口、测试与文档",
            "requirement_summary": "实现接口",
            "branch": "feat/api",
            "base_ref": "main",
            "latest_commit_sha": "b" * 40,
            "latest_head_sha": "b" * 40,
            "pull_request_id": 12,
            "submissions": [
                {
                    "commit_sha": "b" * 40,
                    "summary": "补齐测试",
                }
            ],
        }
    )

    assert "累计摘要：累计改动：接口、测试与文档" in text
    assert "PR：12" in text
    assert "bbbbbbbb 补齐测试" in text


def test_clarification_block_supports_direct_handoff_or_a_question() -> None:
    text = clarification_block({"reason": "根据会话继续判断"})
    assert "target_intent" in text
    assert "仍无法区分用户意图时才提问" in text
    assert "<CLARIFY>" in text
    assert '"steps"' in text
    assert "coding" in text and "review" not in text
    assert "置信度" not in text


def test_no_clarification_means_no_block() -> None:
    assert clarification_block(None) == ""


async def test_native_context_shared_with_subagent_and_isolated_between_turns(monkeypatch, logical_turn_id):

    from langgraph.store.memory import InMemoryStore

    from ai_coding_harness.backends.user_preferences import UserPreferenceStore

    store = InMemoryStore()
    for user_id in (1, 2):
        await UserPreferenceStore(store, user_id).save("git.branch", f"branch-rule-{user_id}")
    prompts = []
    seen = {}
    tasks = {}

    class Probe(AgentMiddleware):
        async def abefore_agent(self, state, runtime):
            seen.setdefault(runtime.context.request.message, []).append(runtime.context)
            assert runtime.context.skills.catalog == {}

        async def awrap_model_call(self, request, handler):
            prompts.append((request.runtime.context.session.user_id, request.system_message.text))
            return await handler(request)

    @tool
    def inspect_turn(runtime: ToolRuntime[TurnContext]) -> str:
        """Report the current turn."""
        seen[runtime.context.request.message].append(runtime.context)
        tasks[runtime.context.request.message] = current_task()
        return "ok"

    class Script(_Recorder):
        child: bool = False

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if not self.child and messages[-1].type == "human":
                todo = AIMessage(content="", tool_calls=[{
                    "name": "write_todos", "id": "todo",
                    "args": {"todos": [{"id": "t1", "content": "inspect", "status": "in_progress"}]},
                }])
                return ChatResult(generations=[ChatGeneration(message=todo)])
            if messages[-1].type == "tool" and messages[-1].tool_call_id != "todo":
                return super()._generate(messages)
            call = {"name": "inspect_turn", "args": {}} if self.child else {
                "name": "task", "args": {"description": "inspect", "subagent_type": "probe", "parent_todo_id": "t1"},
            }
            message = AIMessage(content="", tool_calls=[dict(call, id="probe-call")])
            return ChatResult(generations=[ChatGeneration(message=message)])

    model, child = Script(), Script(child=True)
    agent = build_agent(
        model=model, backend=None, tools=[], store=store, checkpointer=None, system_prompt="main",
        middleware=[*graph_middleware("main", model), Probe()],
        subagents=[{
            "name": "probe", "description": "probe", "system_prompt": "probe", "model": child,
            "tools": [inspect_turn], "middleware": [*graph_middleware("coder", child), Probe()],
        }],
    )

    async def run(message):
        from ai_coding_harness.session.task_context import TaskContext
        from tests.turn_context import turn_context

        repo = 1 if message == "one" else 2
        task = TaskContext(1, repo, f"/repo/{repo}", task_id=repo)
        context = turn_context(task=task)
        context.request.message = message
        context.session.user_id = repo
        stream = await agent.astream_events(
            {"messages": [{"role": "user", "content": message}]},
            context=context, version="v3",
        )
        async for _ in stream:
            pass
        assert seen[message] == [context, context, context]
        assert tasks[message] is task

    await asyncio.gather(run("one"), run("two"))
    assert len(prompts) == 10
    for user_id, text in prompts:
        assert f"branch-rule-{user_id}" in text
        assert f"branch-rule-{3 - user_id}" not in text
