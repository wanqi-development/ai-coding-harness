"""``_run_agent`` 的事件流处理：方案进度推送、正文/待办的下发与落库。

不跑真 LLM、不连库：agent 事件流用假的喂进去，方案读取打桩。
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.config import ModelConfig, Settings
from ai_coding_harness.core.stream import RUN_EVENT_KIND

#: 假件的模型配置：2026-10-15 起没有 ``.env`` 出厂默认，模型名与窗口都得由「模型配置」
#: 那几行给出 —— 桩件里也要有行，否则主控的模型名 / 窗口解析出来是空的。
FAKE_MODEL_ROWS: dict[str, ModelConfig] = {
    "qa": ModelConfig(model="gpt", api_key="k", base_url="https://gpt/v1", context_window=128_000),
    "analysis": ModelConfig(
        model="gpt", api_key="k", base_url="https://gpt/v1", context_window=128_000
    ),
    "plan": ModelConfig(model="glm", api_key="k", base_url="https://glm/v1", context_window=128_000),
    "coding": ModelConfig(
        model="glm", api_key="k", base_url="https://glm/v1", context_window=128_000
    ),
    "review": ModelConfig(
        model="kimi", api_key="k", base_url="https://kimi/v1", context_window=256_000
    ),
    "coder": ModelConfig(model="ds", api_key="k", base_url="https://ds/v1", context_window=1_048_576),
}

#: 桩件共用的那份 Settings（显式给行，别读本机 .env）
FAKE_SETTINGS = Settings(_env_file=None, agent_models=FAKE_MODEL_ROWS)
from ai_coding_harness.observability.run_log import AgentRunLog
from ai_coding_harness.server import service as service_mod
from ai_coding_harness.server.service import HarnessService, plan_payload
from ai_coding_harness.server.turn.records import TurnRecords
from tests.v3_events import (
    SUB_NS,
    FakeAgent,
    reasoning,
    sub_ns,
    todo_delta,
    todo_finish,
    todo_start,
    tool_finish,
    tool_start,
)
from tests.v3_events import (
    text as text_delta,
)

#: 假事件里没有用量信息、也没压过上下文时，记录上那份账的形状（用真代码算出来，免得手抄
#: 漂移 —— 与 ``test_composite_backend`` 学到的教训同理：别把错误假设抄成断言）。
#: context 跟着**本轮主控形态**走：这里的用例跑的是 coding → GLM 的窗口；
#: ``model`` 那一格由 service 收尾时补（2026-10-14 加的「这条回答是哪个模型说的」），
#: 用的还是同一个解析函数，免得手抄。
#: 上下文那两行也跟着**运行期配置**走（设置页可改），所以从同一份 Settings 取，别手抄
_DEFAULTS = Settings()
EMPTY_USAGE = {
    **AgentRunLog().usage_snapshot(
        context={
            "input": 0,
            "window": 128_000,
            "ratio": 0.0,
            "compressed": 0,
            "compressed_now": False,
            "warn_ratio": _DEFAULTS.context_warn_ratio,
            "alert_ratio": _DEFAULTS.context_alert_ratio,
        }
    ),
    "model": service_mod._main_model(FAKE_SETTINGS, "coding"),
    "tool_calls": 0,
    "calls_by_role": {},
}


def _plan(**over) -> SimpleNamespace:
    base = {
        "id": 1,
        "title": "测试方案",
        "status": "executing",
        "updated_at": datetime(2026, 9, 15, 12, 0, tzinfo=UTC),
        "steps": [{"index": 1, "goal": "第一步", "status": "running"}],
        # 方案全文：聊天里那条「方案」链接点开就地展开的就是它（见 service.plan_payload）
        "content": "# 测试方案\n\n一、二、三。",
    }
    base.update(over)
    return SimpleNamespace(**base)


class TestPlanPayload:
    def test_maps_fields(self):
        payload = plan_payload(
            _plan(
                steps=[
                    {
                        "index": 2,
                        "goal": "改 A",
                        "status": "done",
                        "files": ["a.py"],
                        "done_criteria": "测试过",
                    }
                ]
            )
        )
        assert payload["plan_id"] == 1
        assert payload["title"] == "测试方案"
        assert payload["status"] == "executing"
        assert payload["updated_at"].startswith("2026-09-15T12:00:00")
        assert payload["steps"] == [
            {
                "index": 2,
                "goal": "改 A",
                "status": "done",
                "files": ["a.py"],
                "done_criteria": "测试过",
            }
        ]

    def test_drops_unrenderable_steps(self):
        """历史脏数据里的非 dict 条目直接跳过，别让一个坏步骤打挂整个面板。"""
        payload = plan_payload(_plan(steps=["纯文本", {"index": 1, "goal": "好的一步"}]))
        assert [s["goal"] for s in payload["steps"]] == ["好的一步"]

    @pytest.mark.parametrize("steps", [None, "不是数组", 42])
    def test_non_list_steps_becomes_empty(self, steps):
        assert plan_payload(_plan(steps=steps))["steps"] == []

    def test_missing_goal_and_status_get_defaults(self):
        payload = plan_payload(_plan(steps=[{"index": 3}]))
        assert payload["steps"] == [
            {"index": 3, "goal": "", "status": "pending", "files": None, "done_criteria": None}
        ]


class _FakeDb:
    @asynccontextmanager
    async def session(self):
        yield None


class _FakeManager:
    def __init__(self, events: list[dict]) -> None:
        self._events = events

    def get_agent(self, runtime, session, profile):
        return FakeAgent(self._events)

    def thread_id(self, session):
        return "thread-1"


def _tool_call(name: str, *, output: str = "ok", call_id: str = "t1") -> list[dict]:
    """一次工具调用的两帧：v3 把工具名放在 started，收尾那帧只有 output。"""
    return [tool_start(name, call_id=call_id), tool_finish(call_id=call_id, output=output)]


def _run_event(**over: object) -> dict:
    payload = {
        "kind": RUN_EVENT_KIND,
        "node_kind": "handoff",
        "phase": "start",
        "run_id": "handoff:call_1",
        "parent_run_id": "outer",
        "root_run_id": "handoff:call_1",
        "name": "handoffTask",
        "status": "running",
        "data": {"from": "plan", "to": "coding"},
    }
    payload.update(over)
    return {"method": "custom", "params": {"namespace": [], "data": payload}}


@pytest.fixture
def plan_reads(monkeypatch) -> list[int]:
    """打桩 dao.get_latest_plan，返回调用次数计数（记录每次读库都发生了）。"""
    reads: list[int] = []
    plan = _plan()

    async def fake_get_latest_plan(db, *, session_id):
        reads.append(session_id)
        return plan

    async def fake_add_record(db, **kwargs):
        return None

    async def fake_plan_record_exists(db, *, session_id, plan_id):
        # 这里的用例只关心 plan 帧；去重判据另在 ``TestPlanRecord`` 里单独验
        return False

    monkeypatch.setattr(service_mod.dao, "get_latest_plan", fake_get_latest_plan)
    monkeypatch.setattr(service_mod.dao, "plan_record_exists", fake_plan_record_exists)
    monkeypatch.setattr(service_mod.dao, "add_record", fake_add_record)
    return reads


async def _run(
    events: list[dict],
    terms: tuple[str, ...] = (),
    *,
    intent: str = "coding",
    pr_refs: dict[str, str] | None = None,
    review: dict | None = None,
    bound_plan: int | None = None,
) -> list[dict]:
    class Agent(FakeAgent):
        async def astream_events(self, *args, context, **kwargs):
            if bound_plan is not None:
                from ai_coding_harness.session.task_context import TaskContext
                from tests.turn_context import turn_context

                context.runtime = turn_context(task=TaskContext(42, 5, "/repo", plan_id=bound_plan)).runtime
                context.plan.bind(bound_plan)
            context.pr.refs = pr_refs
            context.pr.review_payload = review
            return await super().astream_events(*args, context=context, **kwargs)

    svc = HarnessService(
        settings=FAKE_SETTINGS, manager=_FakeManager([]), database=_FakeDb()
    )
    session = SimpleNamespace(public_id=uuid.uuid4(), db_id=42)
    runtime = SimpleNamespace(sandbox=None, backend=None, agents={})
    return [
        e
        async for e in svc._executor.execute(
            TurnContext(session, runtime, TurnRequest(message="做点事")), intent, terms,
            agent=Agent(events), graph_input={"messages": [{"role": "user", "content": "做点事"}]},
        )
    ]


class TestPlanEventWiring:
    async def test_save_review_emits_the_structured_review_card(self):
        review = {"review_id": 7, "status": "completed", "findings": []}
        out = await _run(_tool_call("save_review"), review=review)

        assert [event for event in out if event["type"] == "review"] == [
            {"type": "review", "review": review}
        ]

    async def test_custom_handoff_run_events_are_forwarded(self):
        out = await _run([_run_event()])
        runs = [e for e in out if e["type"] == "run"]

        assert runs == [
            {
                "type": "run",
                "run": {
                    "kind": RUN_EVENT_KIND,
                    "node_kind": "handoff",
                    "phase": "start",
                    "run_id": "handoff:call_1",
                    "parent_run_id": "outer",
                    "root_run_id": "handoff:call_1",
                    "name": "handoffTask",
                    "status": "running",
                    "data": {"from": "plan", "to": "coding"},
                },
            }
        ]

    async def test_handoff_run_tree_is_saved_for_refresh(
        self, monkeypatch, plan_reads
    ):
        records: list[dict] = []

        async def fake_record(self, session, **kwargs):
            records.append(kwargs)

        monkeypatch.setattr(TurnRecords, "record", fake_record)

        await _run([_run_event()])

        parts = records[0]["extra"]["parts"]
        handoff = next(part for part in parts if part["kind"] == "handoff")
        assert handoff["events"][0]["run_id"] == "handoff:call_1"
        assert handoff["events"][0]["parent_run_id"] == "outer"

    async def test_handoff_reasoning_is_live_only_and_not_saved(
        self, monkeypatch, plan_reads
    ):
        records: list[dict] = []

        async def fake_record(self, session, **kwargs):
            records.append(kwargs)

        monkeypatch.setattr(TurnRecords, "record", fake_record)
        thought = _run_event(
            node_kind="model",
            phase="delta",
            run_id="handoff:call_1:model",
            parent_run_id="handoff:call_1",
            content="只在实时显示",
            data={"part": "reasoning"},
        )

        out = await _run([_run_event(), thought])
        live = [event for event in out if event["type"] == "run"]
        assert any(
            (event["run"].get("data") or {}).get("part") == "reasoning"
            for event in live
        )

        handoff = next(part for part in records[0]["extra"]["parts"] if part["kind"] == "handoff")
        saved = handoff["events"]
        assert all(
            (event.get("data") or {}).get("part") != "reasoning"
            for event in saved
        )

    async def test_emits_plan_snapshot_after_plan_tool(self, plan_reads):
        out = await _run(_tool_call("recordPlanStep"))
        plans = [e for e in out if e["type"] == "plan"]
        assert len(plans) == 1
        assert plans[0]["plan"]["plan_id"] == 1
        assert plans[0]["plan"]["steps"][0]["status"] == "running"
        assert plan_reads == [42]

    @pytest.mark.parametrize(
        "tool", ["openWorkTask", "recordPlanStep", "update_step_definition", "create_pr", "updatePlanStatus"],
    )
    async def test_resumed_plan_updates_its_own_card(self, monkeypatch, plan_reads, tool):
        async def get_selected(db, *, session_id, plan_id):
            assert (session_id, plan_id) == (42, 17)
            return _plan(id=17, status="done" if tool == "create_pr" else "executing")

        monkeypatch.setattr(service_mod.dao, "get_plan", get_selected)
        events = await _run(_tool_call(tool), bound_plan=17)
        plan, = [e["plan"] for e in events if e["type"] == "plan"]
        assert plan["plan_id"] == 17
        if tool == "create_pr":
            assert plan["status"] == "done"
        assert not plan_reads

    async def test_dedupes_identical_snapshots(self, plan_reads):
        """同一状态连推两次工具调用，只发一帧（读还是每次都读，读的是最新值）。"""
        out = await _run([*_tool_call("recordPlanStep"), *_tool_call("recordPlanStep", call_id="t2")])
        assert len([e for e in out if e["type"] == "plan"]) == 1
        assert len(plan_reads) == 2

    @pytest.mark.parametrize("name", ["execute", "read_file", "write_todos", "create_pr"])
    async def test_ignores_other_tools(self, name, plan_reads):
        out = await _run(_tool_call(name))
        assert [e for e in out if e["type"] == "plan"] == []
        assert plan_reads == []

    async def test_tool_event_still_emitted_for_plan_tools(self, plan_reads):
        """加钩子不能把原来的 tool 事件吃掉（起止各一帧）。"""
        out = await _run(_tool_call("updatePlanStatus"))
        # usage 帧的数量不在这里钉（跑动中每个进度点都会推一帧，见 test_token_usage）
        assert [e["type"] for e in out if e["type"] != "usage"] == ["tool", "tool", "plan", "ai"]
        assert out[-1]["type"] == "usage"

    @pytest.mark.parametrize(
        "name",
        ["create_plan", "deletePlan", "updatePlanStatus", "recordPlanStep", "update_step_definition"],
    )
    async def test_every_plan_writing_tool_pushes_a_snapshot(self, name, plan_reads):
        """改方案的每一个工具都要推快照 —— 漏一个，前端面板就停在旧状态上。"""
        out = await _run(_tool_call(name))

        assert [e for e in out if e["type"] == "plan"], name

    async def test_a_read_only_plan_tool_pushes_nothing(self, plan_reads):
        """``get_plan`` 只读：读了不该动面板。"""
        out = await _run(_tool_call("get_plan"))

        assert [e for e in out if e["type"] == "plan"] == []
        assert plan_reads == []

    async def test_a_deleted_plan_pushes_a_null_snapshot(self, monkeypatch, plan_reads):
        """软删之后库里可能一份方案都不剩：这时也得推一帧 ``plan: null`` ——
        不推的话前端会一直显示那份已经不存在的方案。"""
        reads: list[object] = []

        async def fake(db, *, session_id):
            reads.append(session_id)
            return _plan() if len(reads) == 1 else None

        monkeypatch.setattr(service_mod.dao, "get_latest_plan", fake)

        out = await _run(
            [*_tool_call("updatePlanStatus"), *_tool_call("deletePlan", call_id="t2")]
        )

        plans = [e for e in out if e["type"] == "plan"]
        assert len(plans) == 2, "写入推一帧、删除再推一帧"
        assert plans[0]["plan"] is not None
        assert plans[1]["plan"] is None

    async def test_no_plan_row_means_no_event(self, monkeypatch, plan_reads):
        async def no_plan(db, *, session_id):
            return None

        monkeypatch.setattr(service_mod.dao, "get_latest_plan", no_plan)
        out = await _run(_tool_call("recordPlanStep"))
        assert [e for e in out if e["type"] == "plan"] == []

    async def test_read_failure_does_not_break_the_stream(self, monkeypatch, plan_reads):
        async def boom(db, *, session_id):
            raise RuntimeError("库挂了")

        monkeypatch.setattr(service_mod.dao, "get_latest_plan", boom)
        out = await _run(_tool_call("recordPlanStep"))
        # 最后一帧固定是本轮的账（usage）：读方案失败不该把它也带走
        assert [e["type"] for e in out if e["type"] != "usage"] == ["tool", "tool", "ai"]
        assert "未取得可确认的执行结论" in out[-2]["content"]
        assert out[-1]["type"] == "usage"

    async def test_finished_frame_carries_the_name_resolved_from_started(self, plan_reads):
        """v3 的 tool-finished 不带工具名，得靠 tool_call_id 从 started 那帧配对回来。"""
        out = await _run(_tool_call("updatePlanStatus"))
        assert [e["name"] for e in out if e["type"] == "tool"] == ["updatePlanStatus", "updatePlanStatus"]


# ---------------------------------------------------------------------------
# 用户可见流：正文 / 待办两条通道，子智能体整条不出
# ---------------------------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch) -> list[dict]:
    """收集落库记录（顺带把方案读取打桩成「没有方案」）。"""
    records: list[dict] = []

    async def fake_add_record(db, **kwargs):
        records.append(kwargs)

    async def no_plan(db, *, session_id):
        return None

    monkeypatch.setattr(service_mod.dao, "add_record", fake_add_record)
    monkeypatch.setattr(service_mod.dao, "get_latest_plan", no_plan)
    return records


class TestPlanRecord:
    """方案要作为**聊天记录**出现（前端那条链接就靠它），且同一份方案只写一条。

    回归背景：方案原先只在右侧面板显示，``session_records`` 里从来没有 ``type='plan'``
    的行；面板取消之后，方案改由聊天流承载，就必须落库 —— 否则刷新页面方案就没了。
    """

    async def test_the_first_plan_is_recorded_once(self, monkeypatch):
        records: list[dict] = []
        written: set[int] = set()

        async def fake_get_latest_plan(db, *, session_id):
            return _plan()

        async def fake_plan_record_exists(db, *, session_id, plan_id):
            return plan_id in written

        async def fake_add_record(db, **kwargs):
            records.append(kwargs)
            if kwargs.get("ref_id") is not None:
                written.add(int(kwargs["ref_id"]))

        monkeypatch.setattr(service_mod.dao, "get_latest_plan", fake_get_latest_plan)
        monkeypatch.setattr(service_mod.dao, "plan_record_exists", fake_plan_record_exists)
        monkeypatch.setattr(service_mod.dao, "add_record", fake_add_record)

        await _run(_tool_call("recordPlanStep"))

        # 轮末还会回填一条 assistant，这里只看方案那条
        plans = [r for r in records if r["type"] == "plan"]
        assert len(plans) == 1
        record = plans[0]
        assert record["ref_id"] == 1, "按 plan_id 关联，去重与「点开看哪份」都靠它"
        assert record["summary"] == "测试方案"
        assert record["content"] == "# 测试方案\n\n一、二、三。", "全文进记录：链接就地展开靠它"
        assert record["extra"]["steps"][0]["goal"] == "第一步"

        # 同一份方案再改一次（另起一轮）：不再追加第二条
        await _run(_tool_call("recordPlanStep", call_id="t2"))

        assert len([r for r in records if r["type"] == "plan"]) == 1, (
            "方案被反复改也只该在聊天流里出现一次"
        )

    async def test_a_deleted_plan_writes_nothing(self, monkeypatch):
        """方案被删（``plan: null``）时不再写第二条 —— 没有内容可展示。"""
        records: list[dict] = []
        reads: list[int] = []

        async def fake_get_latest_plan(db, *, session_id):
            reads.append(session_id)
            return _plan() if len(reads) == 1 else None

        async def fake_plan_record_exists(db, *, session_id, plan_id):
            return any(r.get("ref_id") == plan_id for r in records)

        async def fake_add_record(db, **kwargs):
            records.append(kwargs)

        monkeypatch.setattr(service_mod.dao, "get_latest_plan", fake_get_latest_plan)
        monkeypatch.setattr(service_mod.dao, "plan_record_exists", fake_plan_record_exists)
        monkeypatch.setattr(service_mod.dao, "add_record", fake_add_record)

        out = await _run(
            [*_tool_call("updatePlanStatus"), *_tool_call("deletePlan", call_id="t2")]
        )

        plans = [e for e in out if e["type"] == "plan"]
        assert plans[-1]["plan"] is None, "删掉之后要推一帧 plan: null"
        assert [r["type"] for r in records].count("plan") == 1, "删除不该再写第二条"


class TestUserVisibleStream:
    async def test_subagent_text_is_suppressed_but_reasoning_is_not(self, plan_reads):
        """coder 的旁白属于内部编排；思考按 2026-10-17 口径单独下发。"""
        out = await _run(
            [
                *_tool_call("task"),
                text_delta("Let me look at the repo first.", ns=SUB_NS, agent="coder"),
                reasoning("先看代码。", ns=SUB_NS, agent="coder"),
            ]
        )
        reply, = [e["content"] for e in out if e["type"] == "ai"]
        assert "未取得可确认的执行结论" in reply
        assert "Let me look at the repo first." not in reply
        assert [e for e in out if e["type"] == "reasoning"] == [
            {"type": "reasoning", "content": "先看代码。", "agent": "coder"}
        ]

    async def test_subagent_todos_without_a_main_list_are_dropped(self, plan_reads):
        """主清单没建时没有当前进度落点，子清单不单独造容器。"""
        ns = sub_ns("t1")  # 与 task 的 call_id 对上，排除「没记成委派」
        out = await _run(
            [
                tool_start("task", call_id="t1", input={"subagent_type": "coder"}),
                tool_finish(call_id="t1", output="ok"),
                todo_start(ns=ns, agent="coder"),
                todo_delta(
                    '{"todos":[{"content":"子任务","status":"pending"}]}',
                    ns=ns,
                    agent="coder",
                ),
                todo_finish([{"content": "子任务"}], ns=ns, agent="coder"),
            ]
        )
        frames = [e for e in out if e["type"] == "todos"]
        assert frames == []

    async def test_subagent_todos_land_under_the_running_item(self, recorded):
        """一条链路走通：主清单 → 委派 → 子清单，SSE 与落库都该是嵌套的样子。"""
        ns = sub_ns("t1")
        out = await _run(
            [
                todo_start(),
                todo_finish(
                    [
                        {"content": "看仓库", "status": "completed"},
                        {"content": "改代码", "status": "in_progress"},
                    ]
                ),
                *_tool_call("task"),
                todo_start(ns=ns, agent="coder"),
                todo_finish([{"content": "读 diff"}], ns=ns, agent="coder"),
            ]
        )
        tree = [
            {"content": "看仓库", "status": "completed"},
            {
                "content": "改代码",
                "status": "in_progress",
                "children": [{"content": "读 diff", "status": "pending"}],
            },
        ]
        assert [e["items"] for e in out if e["type"] == "todos"][-1] == tree
        assert recorded[-1]["extra"]["parts"][-1] == {"kind": "todos", "items": tree}

    async def test_task_frame_still_emitted_for_the_frontend(self, plan_reads):
        """过滤的是文本，不是工具帧 —— 前端仍要知道「委派了子智能体」。"""
        out = await _run(
            [*_tool_call("task"), text_delta("Let me look.", ns=SUB_NS, agent="coder")]
        )
        # 子智能体的正文被过滤，但工具帧与账都得留着
        assert [e["type"] for e in out if e["type"] != "usage"] == ["tool", "tool", "ai"]
        assert out[-1]["type"] == "usage"

    async def test_delegation_frames_carry_the_subagent_role(self, plan_reads):
        """``task`` 起止两帧都带上角色 —— 前端靠它说「正在编码」而不是「正在处理子任务」。

        收尾帧也带：不带的话子智能体一返回，提示就翻回泛化文案，而主智能体还要想几秒。
        """
        out = await _run(
            [
                tool_start("task", call_id="t1", input={"subagent_type": "coder"}),
                tool_finish(call_id="t1", output="ok"),
            ]
        )
        assert [e["agent"] for e in out if e["type"] == "tool"] == ["coder", "coder"]

    @pytest.mark.parametrize("bad_input", ["not-a-dict", {}, {"subagent_type": ""}])
    async def test_delegation_without_a_role_carries_no_agent_key(self, bad_input, plan_reads):
        """取不到角色就不带这个键（前端那层再退回泛化文案），别推一个空串过去。"""
        out = await _run(
            [
                tool_start("task", call_id="t1", input=bad_input),
                tool_finish(call_id="t1", output="ok"),
            ]
        )
        assert [e for e in out if e["type"] == "tool"]
        for frame in out:
            assert "agent" not in frame

    async def test_other_tool_frames_carry_no_role(self, plan_reads):
        """普通工具帧形状不变：没有 ``agent`` 这个键。"""
        out = await _run(_tool_call("read_file"))
        assert [e for e in out if e["type"] == "tool"]
        for frame in out:
            assert "agent" not in frame

    async def test_main_agent_answer_passes_through(self, plan_reads):
        out = await _run([text_delta("我先看一下仓库。")])

        # 末尾那帧是本轮的账（见下一条用例的说明）
        assert out[:1] == [{"type": "progress_text", "content": "我先看一下仓库。"}]
        assert [e["type"] for e in out] == ["progress_text", "ai", "usage"]

    async def test_reasoning_is_a_separate_transient_event(self, plan_reads):
        """思考单独下发（前端展示），但仍不是正文。"""
        out = await _run([reasoning("先核对文件。"), text_delta("方案如下。")])

        assert [e for e in out if e["type"] == "ai"] == [{"type": "ai", "content": "方案如下。"}]
        assert [e for e in out if e["type"] == "reasoning"] == [
            {"type": "reasoning", "content": "先核对文件。", "agent": "main"}
        ]

    async def test_subagent_reasoning_is_emitted_with_its_role(self, plan_reads):
        """2026-10-17 口径：子智能体的思考也发，前端按角色分段展示。"""
        out = await _run(
            [
                *_tool_call("task"),
                reasoning("子智能体的推理", ns=SUB_NS, agent="coder"),
                reasoning("先核对文件。"),
                text_delta("已拿到方案。"),
            ]
        )

        assert [e for e in out if e["type"] == "reasoning"] == [
            {"type": "reasoning", "content": "子智能体的推理", "agent": "coder"},
            {"type": "reasoning", "content": "先核对文件。", "agent": "main"},
        ]

    async def test_todos_progress_is_streamed_then_closed(self, plan_reads):
        out = await _run(
            [
                text_delta("先列清单。"),
                todo_start(),
                todo_delta('{"todos":[{"content":"读代码","status":"pending"}]}'),
                todo_finish([{"content": "读代码", "status": "completed"}]),
                *_tool_call("write_todos"),
                text_delta("执行完成。"),
            ]
        )
        kinds = [(e["type"], e.get("items") or e.get("content")) for e in out if e["type"] != "tool"]
        # 收尾那帧是权威值：状态从 pending 订正成 completed；同一棵树，整体替换
        # 最后那帧是本轮的账（usage）：不带 items / content，所以第二格是 None
        assert kinds == [
            ("progress_text", "先列清单。"),
            ("todos", [{"content": "读代码", "status": "pending"}]),
            ("todos", [{"content": "读代码", "status": "completed"}]),
            ("usage", None),
            ("progress_text", "执行完成。"),
            ("ai", "执行完成。"),
            ("usage", None),
        ]

    async def test_record_keeps_only_the_answer_and_no_parts_without_todos(self, recorded):
        """纯正文的回合不写 parts：content 已经够回放，别给每条记录都挂一份镜像。"""
        await _run(
            [
                *_tool_call("task"),
                reasoning("子智能体的推理", ns=SUB_NS, agent="coder"),
                reasoning("先核对文件。"),
                text_delta("已拿到方案。"),
            ]
        )

        record = recorded[-1]
        assert record["content"] == "已拿到方案。"
        assert record["summary"] == "已拿到方案。"
        # 假事件里没有 ``message-finish`` 的用量 → 账是空的（不是没有 usage 这一项：
        # 每一轮都要在记录上留下「这一轮花了多少」的位置，界面据此区分「没花」与「没记」）
        extra = record["extra"]
        assert isinstance(extra.pop("elapsed_ms"), int)
        assert extra == {"intent": "coding", "usage": EMPTY_USAGE}

    async def test_subagent_narration_is_not_persisted(self, recorded):
        """子智能体的文本也不进落库内容，否则重新打开会话又冒出来。"""
        await _run(
            [
                *_tool_call("task"),
                text_delta("Let me inspect the sandbox.", ns=SUB_NS, agent="coder"),
                text_delta("已拿到方案，见右侧面板。"),
            ]
        )

        assert recorded[-1]["content"] == "已拿到方案，见右侧面板。"

    async def test_record_keeps_text_in_order_and_the_tree_last(self, recorded):
        await _run(
            [
                text_delta("先列清单。"),
                todo_start(),
                todo_finish([{"content": "读代码", "status": "completed"}]),
                text_delta("开始动手。"),
            ]
        )

        extra = recorded[-1]["extra"]
        assert isinstance(extra.pop("elapsed_ms"), int)
        assert extra == {
            "intent": "coding",
            "parts": [
                {"kind": "text", "content": "先列清单。开始动手。"},
                {"kind": "todos", "items": [{"content": "读代码", "status": "completed"}]},
            ],
            "usage": EMPTY_USAGE,
        }

    async def test_parts_and_frames_are_redacted(self, recorded):
        """翻译器手上是原文，两个出口（SSE / 落库）都得自己过一遍脱敏。"""
        secret = "glpat-abcdefghijklmnop"
        out = await _run(
            [
                text_delta(f"令牌是 {secret}"),
                todo_start(),
                todo_finish([{"content": f"用 {secret} 登录"}]),
            ],
            terms=(secret,),
        )

        assert secret not in str(out)
        assert secret not in str(recorded[-1])
        assert recorded[-1]["extra"]["parts"][1] == {
            "kind": "todos",
            "items": [{"content": "用 [已脱敏] 登录", "status": "pending"}],
        }


@pytest.mark.parametrize("intent", ["qa", "skill-manager"])
async def test_executor_leaves_skill_sync_to_main_middleware(monkeypatch, intent):
    from unittest.mock import AsyncMock

    query = AsyncMock(return_value=[])
    monkeypatch.setattr("ai_coding_harness.db.dao.skills.published_manifests", query)

    database = _FakeDb()
    svc = HarnessService(settings=FAKE_SETTINGS, manager=_FakeManager([]), database=database)
    session = SimpleNamespace(public_id=uuid.uuid4(), db_id=42, request_actor_id=7)
    runtime = SimpleNamespace(sandbox=object(), backend=None, agents={})
    context = TurnContext(session, runtime, TurnRequest(message="开始"))
    async for _ in svc._executor.execute(
        context, intent, (), agent=FakeAgent([]), graph_input={"messages": [{"role": "user", "content": "开始"}]},
    ):
        pass

    query.assert_not_awaited()
    assert not context.skills.initialized


async def test_removed_skill_does_not_block_resuming_graph(monkeypatch, caplog):
    from unittest.mock import AsyncMock

    from langgraph.types import Command

    from ai_coding_harness.db.models import TurnInterrupt
    from ai_coding_harness.server.interrupts import service as interrupts

    query = AsyncMock(return_value=[])
    monkeypatch.setattr("ai_coding_harness.db.dao.skills.published_manifests", query)

    class Agent(FakeAgent):
        async def astream_events(self, graph_input, *, context, **kwargs):
            assert isinstance(graph_input, Command)
            assert graph_input.resume == {"graph-id": {"choice": "allow"}}
            assert context.skills.initialized and not context.skills.versions
            assert context.request.message == "继续"
            assert context.request.previous_intent == "qa"
            return await super().astream_events(graph_input, context=context, **kwargs)

    database = _FakeDb()
    runtime = SimpleNamespace(sandbox=object(), backend=None)
    agent = Agent([text_delta("继续执行")])
    agent.aget_state = AsyncMock(return_value=SimpleNamespace(interrupts=[
        SimpleNamespace(id="graph-id", value={"approval_id": "approval-id"}),
    ]))
    manager = _FakeManager([])
    manager.ensure_runtime = AsyncMock(return_value=runtime)
    manager.get_agent = lambda *_args: agent
    svc = HarnessService(settings=FAKE_SETTINGS, manager=manager, database=database)
    session = SimpleNamespace(public_id=uuid.uuid4(), db_id=42, request_actor_id=None, repo=None)
    row = TurnInterrupt(
        kind="git_approval", payload={"action": "git", "details": {}}, run_id="run-1",
        thread_id="thread-1", graph_interrupt_id="graph-id",
        status="submitted", response={"decision": "allow"}, resume_execution_id="resume-1",
        continuation={
            "intent": "coding", "message": "继续",
            "state": {
                "intent_context": {"previous_intent": "qa", "dialogue": []},
                "task_context": None,
                "runtime_state": {"skill_snapshot": {"catalog": {}, "versions": [["coder", "compile", 7]]}},
            },
        },
    )
    monkeypatch.setattr(interrupts, "get_request", AsyncMock(return_value=row))
    monkeypatch.setattr(svc._approval_store, "begin_resume", AsyncMock(return_value={"choice": "allow"}))
    monkeypatch.setattr(svc._approval_store, "finish_resume", AsyncMock())
    monkeypatch.setattr(svc._intents, "detect", AsyncMock())
    monkeypatch.setattr(svc._records, "record", AsyncMock())

    events = [event async for event in svc.resume_interrupt(session, "approval-id", "allow")]

    query.assert_awaited_once_with(database, version_ids={7})
    agent.aget_state.assert_awaited_once_with({"configurable": {"thread_id": "thread-1"}})
    svc._intents.detect.assert_not_awaited()
    assert [call.kwargs["type"] for call in svc._records.record.await_args_list] == ["assistant"]
    svc._approval_store.finish_resume.assert_awaited_once_with(session, "approval-id", failed=False)
    assert "version_ids=[7]" in caplog.text
    assert all(event["type"] != "error" for event in events)
    assert any(event.get("content") == "继续执行" for event in events)
    assert events[-1] == {"type": "done"}
