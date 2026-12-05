"""运行日志归属：主智能体 / 子智能体按 ``lc_agent_name`` + ``namespace`` 分开。

不跑真 agent、不联网：按 ``astream_events(version="v3")`` 的真实事件形状（已用离线探针
取过）手工造事件，直接喂给 ``AgentRunLog``。
"""

from __future__ import annotations

import logging
from typing import Any

from ai_coding_harness.observability.logging import (
    _DATEFMT,
    _FORMAT,
    MAIN_AGENT,
    _TraceIdFilter,
)
from ai_coding_harness.observability.run_log import AgentRunLog
from tests.v3_events import (
    MAIN_NS,
    SUB_NS,
    message_finish,
    message_start,
    reasoning,
    text,
    todo_delta,
    todo_start,
)

_LOGGER = "ai_coding_harness.observability.run_log"

def _llm_end(ns: tuple[str, ...] = MAIN_NS, agent: str = "None") -> dict[str, Any]:
    return message_finish(ns=ns, agent=agent, usage={"input_tokens": 120, "output_tokens": 8})


def _messages(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records]


class TestAttribution:
    def test_model_events_use_the_agent_name_when_present(self):
        log = AgentRunLog()
        assert log.actor(_llm_end()) == MAIN_AGENT
        assert log.actor(_llm_end(SUB_NS, agent="planner")) == "planner"

class TestUsage:
    def test_usage_is_still_counted_without_a_completion_log(self, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(message_start())
        log.on_message(_llm_end())
        log.on_message(message_finish())
        snapshot = log.usage_snapshot()
        assert snapshot["totals"] == {"input": 120, "output": 8, "calls": 1}
        assert snapshot["missing"] == 1
        assert not _messages(caplog)

    def test_summary_keeps_elapsed_ms(self, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(message_start(internal=True))
        log.on_message(message_finish(internal=True))
        assert _messages(caplog)[0].endswith("ms")
        assert not log._llm_starts

class TestInternalCallLines:
    """摘要那次调用单独署名 —— 它的 token 花销不能被记成主智能体的正文调用。

    正文那边由 ``stream`` 丢掉，日志这边**故意不丢**：一次十万输入的调用正是要能查账
    的，只是得看得出是谁花的。
    """

    def test_summary_call_gets_its_own_label(self, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(
            message_finish(internal=True, usage={"input_tokens": 106752, "output_tokens": 3506})
        )
        # 3506 输出 tokens 超过「产出明细」的门槛，所以摘要这次也会多一行明细；
        # 这里没喂任何 delta，于是它如实说「没有收到任何输出增量」（而不是假装是 0 字）
        assert _messages(caplog) == [
            "摘要调用完成：输入 106752 / 输出 3506 tokens",
            "本次产出：没有收到任何输出增量",
        ]

    def test_a_normal_call_is_not_logged_at_the_output_layer(self, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(_llm_end())
        assert not _messages(caplog)

    def test_the_actor_is_still_attributed(self, caplog):
        """换的是动作词，归属照旧从 ``lc_agent_name`` 来。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(message_finish(ns=SUB_NS, agent="planner", internal=True))
        (record,) = caplog.records
        assert record.agent == "planner"


class TestOutputDetail:
    """大调用的「产出明细」：那几千上万输出 token 到底花在哪。

    2026-10-12 加：planner 有 4 次调用各吐 8.5k~14.7k 输出 tokens、每次四到六分钟，而它
    下一个动作只是一条 grep —— 光看「输出 N tokens」分不清是**思考**、是**被丢掉的旁白**
    还是**工具参数**。这行把三者分开：两类 delta 各累计字数，工具参数取累加值的最大值。
    """

    def _big_finish(self, *, output: int = 12000, usage: dict | None = None) -> dict:
        return message_finish(
            usage=usage or {"input_tokens": 40000, "output_tokens": output}
        )

    def test_it_splits_visible_text_from_reasoning(self, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(reasoning("想" * 3000))
        log.on_message(text("四字正文"))
        log.on_message(self._big_finish())

        assert "本次产出：可见正文 4 字 / 思考 3000 字" in _messages(caplog)

    def test_the_reasoning_fixture_matches_the_bridge(self):
        """思考那一格的**字段名是 ``reasoning``**（正文才是 ``text``）。

        这条钉的是假事件的形状本身：真身是
        ``_compat_bridge._to_content_delta`` 里那句
        ``{"type": "reasoning-delta", "reasoning": …}``。第一版把这里写成 ``text``，
        于是「读思考」的代码和测试一起错 —— 真机上思考永远是 0 字，测试却全绿。
        """
        block = reasoning("一段思考")["params"]["data"][0]

        assert block["delta"] == {"type": "reasoning-delta", "reasoning": "一段思考"}
        assert text("一段正文")["params"]["data"][0]["delta"] == {
            "type": "text-delta",
            "text": "一段正文",
        }

    def test_a_small_call_does_not_log_the_detail(self, caplog):
        """正常调用是几百 token，这行不该来凑热闹。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(reasoning("想" * 3000))
        log.on_message(_llm_end())  # 8 输出 tokens

        assert not [m for m in _messages(caplog) if m.startswith("本次产出")]

    def test_the_counters_do_not_leak_into_the_next_call(self, caplog):
        """小调用也要把增量取走清零，否则会算到下一次大调用头上（那行就成了假账）。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        body = "正文" * 7
        log.on_message(reasoning("想" * 5000))
        log.on_message(_llm_end())  # 小调用：这 5000 字思考该被它带走
        log.on_message(text(body))
        log.on_message(self._big_finish())

        assert f"本次产出：可见正文 {len(body)} 字 / 思考 0 字" in _messages(caplog)

    def test_a_subagent_call_is_reported_under_its_own_name(self, caplog):
        """要看的正是子智能体那次（planner 的一万 token 输出），归属不能记到主控头上。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(reasoning("想" * 1000, ns=SUB_NS, agent="planner"))
        log.on_message(
            message_finish(
                ns=SUB_NS,
                agent="planner",
                usage={"input_tokens": 40000, "output_tokens": 12000},
            )
        )

        (record,) = [r for r in caplog.records if r.getMessage().startswith("本次产出")]
        assert record.agent == "planner"
        assert "思考 1000 字" in record.getMessage()

    def test_the_gateways_reasoning_tokens_are_reported_when_given(self, caplog):
        """网关单列了思考 token 就一并写出来 —— 那是比字数更硬的证据。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(text("正文"))
        log.on_message(
            self._big_finish(
                usage={
                    "input_tokens": 40000,
                    "output_tokens": 14742,
                    # v3 事件里那份是归一后的 UsageMetadata：思考在 output_token_details
                    # 里、键叫 reasoning（见 _create_usage_metadata）
                    "output_token_details": {"reasoning": 12000},
                }
            )
        )

        assert (
            "本次产出：可见正文 2 字 / 思考 0 字 / 网关记的思考 token 12000"
            in _messages(caplog)
        )

    def test_a_service_tier_prefixed_reasoning_key_is_also_read(self, caplog):
        """按服务档位加前缀的那一格（``priority_reasoning``）同样认得。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(text("正文"))
        log.on_message(
            self._big_finish(
                usage={
                    "input_tokens": 40000,
                    "output_tokens": 14742,
                    "output_token_details": {"priority_reasoning": 7},
                }
            )
        )

        assert "网关记的思考 token 7" in _messages(caplog)[-1]

    def test_the_raw_openai_shape_is_also_read(self, caplog):
        """有的路径给的是 OpenAI 那份原始形状（``completion_tokens_details``）。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(text("正文"))
        log.on_message(
            self._big_finish(
                usage={
                    "input_tokens": 40000,
                    "output_tokens": 14742,
                    "completion_tokens_details": {"reasoning_tokens": 900},
                }
            )
        )

        assert "网关记的思考 token 900" in _messages(caplog)[-1]

    def test_no_reasoning_field_means_no_claim(self, caplog):
        """网关没报这一格就不写：**没报**与**报了 0** 不是一件事。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(text("正文"))
        log.on_message(self._big_finish())

        assert "思考 token" not in _messages(caplog)[-1]

    def test_tool_arguments_are_counted_from_the_accumulated_value(self, caplog):
        """``block-delta`` 给的是**累加值**：同一份 JSON 只算一次，不能相加。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        log.on_message(todo_start())
        log.on_message(todo_delta("a" * 100))
        log.on_message(todo_delta("a" * 300))
        log.on_message(self._big_finish())

        assert "工具参数 300 字" in _messages(caplog)[-1]

    def test_parallel_tool_calls_are_summed_not_maxed(self, caplog):
        """一次消息里可以有好几个工具调用（实测三个并行 read_file/grep）：
        每个 block 自己取累加值的最大值，但 block 之间要**相加**。"""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        log = AgentRunLog()
        for index, length in ((1, 185), (2, 130), (3, 150)):
            log.on_message(todo_start(index=index))
            log.on_message(todo_delta("a" * length, index=index))
        log.on_message(self._big_finish())

        assert "工具参数 465 字" in _messages(caplog)[-1]


class TestAgentField:
    """格式串里的 %(agent)s 必须有值，否则每条日志都会渲染失败。"""

    def test_filter_defaults_agent_to_dash(self):
        record = logging.LogRecord("n", logging.INFO, __file__, 1, "m", None, None)
        _TraceIdFilter().filter(record)
        assert record.agent == "-"

    def test_filter_keeps_explicit_agent(self):
        record = logging.LogRecord("n", logging.INFO, __file__, 1, "m", None, None)
        record.agent = "planner"
        _TraceIdFilter().filter(record)
        assert record.agent == "planner"

    def test_format_renders_agent(self):
        formatter = logging.Formatter(_FORMAT, datefmt=_DATEFMT)
        record = logging.LogRecord("n", logging.INFO, __file__, 1, "m", None, None)
        _TraceIdFilter().filter(record)
        assert "[-]" in formatter.format(record)
        record.agent = "coder"
        assert "[coder]" in formatter.format(record)
