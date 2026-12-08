"""事件流的 token 记账、摘要调用日志与流式产出明细。"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any

from ai_coding_harness.core.stream import (
    event_name,
    is_internal_call,
    metadata_of,
    namespace_of,
    payload_of,
)
from ai_coding_harness.observability.logging import MAIN_AGENT, MAIN_AGENT_NAME

logger = logging.getLogger(__name__)

# 没有名字时的占位值：有的路径 / 版本不带宽，或给的是字符串 "None"（不是 None）
_NO_AGENT = frozenset({"", "None", "none"})

#: 「这一笔是不是主控」的全部可能署名：占位名与 ``graph.py`` 给主智能体的真名。
#: 只用其中之一认不出来 —— 实测主控的 ``lc_agent_name`` 是 ``MAIN_AGENT_NAME``，
#: 于是账被归到一个英文名下，而且峰值输入恒为 0（上下文压力整块失效，2026-10-12 踩到）。
_MAIN_NAMES = frozenset({MAIN_AGENT, MAIN_AGENT_NAME})

#: 中间件自己发起的模型调用（目前只有上下文摘要）在账上的归类名。它的用量挂在
#: 「主控」名下会把这笔开销藏起来 —— 实测单次就是 7 万~8 万输入 tokens。
INTERNAL_ACTOR = "internal"

#: 意图分类那次调用的归类名。它跑在事件流之外（``server/turn/intent.py`` 直接调），
#: 用量由 service 并进同一份账，所以归类名在这里定义、两处共用。
INTENT_ACTOR = "intent"

#: 主智能体在账上的归类名（与 ``MAIN_AGENT`` 同值；账的键是给前端按固定键查的，
#: 所以单独一个常量，将来前端要改口径只动这里）。
MAIN_ACTOR = "main"

#: 「本次产出」那一行的门槛：**输出**超过这么多 token 才记。
#:
#: 这行回答的是「这次调用为什么慢」：输出 1 万 token 而可见正文只有几百字，剩下的不是
#: 思考就是被丢掉的旁白。默认只记大调用（真正的正常调用是几百 token，不该被这行淹掉）；
#: 想每次都看，把它设成 0。
DETAIL_OUTPUT_TOKENS = 2000


def account_key(actor: str) -> str:
    """把执行主角的名字归成账上的归类名：主控（真名或占位名）→ ``MAIN_ACTOR``，其余原样。

    写账与读账（``api/routes/sessions.py`` 的聚合）都用它：本功能刚上线的那几轮把主控
    记在了真名下，读的时候归一次，界面上就不会冒出一个英文名。
    """
    return MAIN_ACTOR if actor in _MAIN_NAMES else actor


def usage_numbers(usage: Any) -> tuple[int, int] | None:
    """把一次调用的用量解成 ``(输入, 输出)``；认不出来返回 ``None``。

    字段名**两种口径都认**（``input_tokens``/``prompt_tokens``、
    ``output_tokens``/``completion_tokens``）：不同 SDK / 网关回的形状不保证一致，
    而这里的返回值要进业务库当账，认不出必须能说「不知道」而不是当成 0
    （见 ``AgentRunLog.usage_snapshot`` 的 ``missing``）。
    """
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens", usage.get("prompt_tokens"))
    outp = usage.get("output_tokens", usage.get("completion_tokens"))
    if inp is None and outp is None:
        return None
    return int(inp or 0), int(outp or 0)


def reasoning_tokens_of(usage: Any) -> int | None:
    """``usage`` 里单列的**思考 token** 数；网关没给这一格就返回 ``None``。

    位置按来源分三种，都是**读上游代码**确认的，不是猜的：

    * v3 事件里那份用量是 LangChain 归一后的 ``UsageMetadata``：思考在
      ``output_token_details`` 里，键就叫 ``reasoning``（按服务档位加前缀，如
      ``priority_reasoning``）—— 见 ``langchain_openai.chat_models.base._create_usage_metadata``；
    * 有的路径直接给 OpenAI 那份原始形状 ``completion_tokens_details.reasoning_tokens``；
    * Responses 那份是 ``output_tokens_details.reasoning_tokens``。

    认不出来**不当 0** —— 「没报」与「报了 0」是两件事，这正是这一行要看的东西。
    """
    if not isinstance(usage, dict):
        return None
    details = usage.get("output_token_details")
    if isinstance(details, dict):
        for key, value in details.items():
            if str(key).endswith("reasoning") and value is not None:
                return _as_int(value)
    for key in ("completion_tokens_details", "output_tokens_details"):
        nested = usage.get(key)
        if not isinstance(nested, dict):
            continue
        value = nested.get("reasoning_tokens")
        if value is not None:
            return _as_int(value)
    return None


def _as_int(value: Any) -> int | None:
    """数字就当数字用，认不出的返回 ``None``（不猜、也不当 0）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def usage_of(event: dict) -> str:
    """从 ``message-finish`` 事件里取 token 用量（**给日志看的那一行**）。

    v3 把用量挂在 ``message-finish`` 的载荷上（bridge 逐块累加后写 ``usage``），
    v2 那份 ``data["output"].usage_metadata`` 已经不存在了。

    记账走 ``usage_numbers``（同一份解析），这里只管渲染成人可读的一行。
    """
    payload = payload_of(event)
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not usage:
        return "（无用量信息）"
    numbers = usage_numbers(usage)
    if numbers is None:
        return str(usage)
    return f"输入 {numbers[0]} / 输出 {numbers[1]} tokens"


class AgentRunLog:
    """把一次主智能体运行的事件流翻译成带执行主角的运行日志。

    除日志外还顺手**记账**：每次 LLM 调用的 token 用量按执行主角累加
    （``usage_snapshot``），供界面把「这一轮的钱花在谁身上」显示出来。
    两件事共用同一份事件流与同一个归属判定，所以账与日志不会各说各话。
    """

    def __init__(self, *, prefix: str = "") -> None:
        #: 日志行前缀。默认空；能力交接的内层那一轮用 ``"handoff "`` —— 它跑在
        #: 同名 logger 上，不加前缀就与外层完全混在一起，事后分不清是谁的调用。
        self._prefix = prefix
        #: 当前日志行属于哪个 run / 哪个父 run；只有 handoff 内层会设置。
        #: 写进正文而不是改全局日志格式，旧日志与现有格式串都不受影响。
        self._active_run_id = ""
        self._active_parent_run_id = ""
        # (namespace, 是不是中间件内部调用) → 本次模型调用的起始时刻。
        # 主控与子智能体会并发调模型，所以按 namespace 各自配对；内部调用（摘要）
        # 会与主控撞同一个 namespace，再叠一层 internal 标记才分得开。
        self._llm_starts: dict[tuple[tuple[str, ...], bool], float] = {}
        # 执行主角 → [输入 tokens, 输出 tokens, 调用次数]（``usage_snapshot`` 的原料）
        self._usage: dict[str, list[int]] = {}
        # 平台没回用量的调用次数 —— 账上的缺口要能看见，不能悄悄当成 0
        self._usage_missing = 0
        # 主控单次调用的最大输入 tokens，用于排查用量峰值。
        self._main_peak_input = 0
        # **主控**这一轮最后一次调用的输入 tokens。压缩过的轮次用它而不是峰值：
        # 摘要是在主控那次超标的调用里发起的，所以那一轮的**末值**才是压缩后的真实占用，
        # 用峰值会让压力条永久停在「接近压缩线」（历史其实已经掉到 10%）。
        self._main_last_input = 0
        self._latest_delegate: tuple[str, int] | None = None
        # 本轮出现过中间件内部调用（目前只有上下文摘要）＝ 这一轮发生了压缩。
        # 它是**现成的**信号：摘要只在压缩时发起，不必去上游埋钩子。
        self._compressions = 0
        #: namespace → [可见正文字数, 思考字数]。两类 delta 都是**增量**，直接累加；
        #: 每次 ``message-finish`` 取走并清零（小调用也要清，否则会算到下一次大调用头上）。
        self._delta_chars: dict[tuple[str, ...], list[int]] = {}
        #: (namespace, block 下标) → 工具参数的最大长度。``block-delta`` 给的是**累加值**
        #: 不是增量，所以取最大值而不是求和 —— 求和会把同一份 JSON 数好几遍。
        self._arg_chars: dict[tuple[tuple[str, ...], Any], int] = {}

    @staticmethod
    def _named(event: dict) -> str | None:
        """``messages`` 事件里自报的智能体名；主智能体那份占位值当作没名字。"""
        raw = metadata_of(event).get("lc_agent_name")
        name = "" if raw is None else str(raw)
        return name if name and name not in _NO_AGENT else None

    def actor(self, event: dict) -> str:
        """模型事件的执行主角，缺省时归主智能体。"""
        return self._named(event) or MAIN_AGENT

    def set_run_context(self, run_id: str, parent_run_id: str = "") -> None:
        """标下一条日志的 run 父子关系；空串表示根层，不写标记。"""
        self._active_run_id = run_id
        self._active_parent_run_id = parent_run_id

    def _log(self, actor: str, message: str, *args: Any) -> None:
        trace = (
            f"[run={self._active_run_id} parent={self._active_parent_run_id or '-'}] "
            if self._active_run_id
            else ""
        )
        logger.info(f"{self._prefix}{trace}{message}", *args, extra={"agent": actor})

    # -- 记账 --------------------------------------------------------------
    def _accumulate(self, actor: str, numbers: tuple[int, int] | None) -> None:
        """把这次调用的用量记到 ``actor`` 名下；认不出用量（``None``）的记一笔 ``missing``。

        ``numbers`` 由调用方解一次传进来：同一条事件既有账要记、又有产出明细要判，
        解两遍容易两处各认一半（一处认得、一处认不得）。
        """
        if numbers is None:
            self._usage_missing += 1
            return
        key = account_key(actor)
        lines = self._usage.setdefault(key, [0, 0, 0])
        lines[0] += numbers[0]
        lines[1] += numbers[1]
        lines[2] += 1
        # The ring uses the main agent's latest input. The tooltip also shows the latest delegate.
        if key == MAIN_ACTOR:
            self._main_peak_input = max(self._main_peak_input, numbers[0])
            self._main_last_input = numbers[0]
        elif key not in {INTERNAL_ACTOR, INTENT_ACTOR} and numbers[0] > 0:
            self._latest_delegate = (key, numbers[0])

    def merge_usage(self, snapshot: Mapping[str, Any], *, restore_delegate: bool = False) -> None:
        """把**另一份账**并进本轮（能力交接的内层那一轮用）。

        内层跑在派生线程、事件流被摘掉，它自己的 ``AgentRunLog`` 记的账不会经过外层；
        交接工具在收尾时把那份快照交回来，这里按主角累加。上下文压力（主控峰值/末值）
        **不动** —— 内层有自己的窗口，混进来会把环图推错。
        """
        by_actor = snapshot.get("by_actor") if isinstance(snapshot, Mapping) else None
        if isinstance(by_actor, Mapping):
            for actor, row in by_actor.items():
                if not isinstance(row, Mapping):
                    continue
                lines = self._usage.setdefault(account_key(str(actor)), [0, 0, 0])
                lines[0] += int(row.get("input", 0) or 0)
                lines[1] += int(row.get("output", 0) or 0)
                lines[2] += int(row.get("calls", 0) or 0)
        if isinstance(snapshot, Mapping):
            self._usage_missing += int(snapshot.get("missing", 0) or 0)
            latest = snapshot.get("latest_delegate")
            if restore_delegate and isinstance(latest, (list, tuple)) and len(latest) == 2:
                role, tokens = latest
                if isinstance(role, str) and isinstance(tokens, int) and tokens > 0:
                    self._latest_delegate = (role, tokens)

    # -- 产出明细（「这次调用为什么慢」） ----------------------------------
    def _note_delta(self, event: dict) -> None:
        """收一片输出增量：正文与思考累加字符数，工具参数按 block 取最大值（它是累加值）。

        **思考那一格的字段名与正文不一样**：``reasoning-delta`` 把文本放在 ``reasoning``
        里，正文才是 ``text-delta`` + ``text``（见
        ``langchain_core.language_models._compat_bridge._to_content_delta``）。照着正文的
        字段名去读思考，读到的永远是 0 字 —— 第一版就是这么错的，而且测试里那份假事件把
        字段名也写成了 ``text``，于是两边一起错、测试还是绿的（2026-10-12 真机一轮才发现）。
        """
        payload = payload_of(event)
        delta = payload.get("delta") if isinstance(payload, dict) else None
        if not isinstance(delta, dict):
            return
        kind = delta.get("type")
        namespace = namespace_of(event)
        if kind in ("text-delta", "reasoning-delta"):
            text = delta.get("text") if kind == "text-delta" else delta.get("reasoning")
            if isinstance(text, str) and text:
                bucket = self._delta_chars.setdefault(namespace, [0, 0])
                bucket[0 if kind == "text-delta" else 1] += len(text)
            return
        if kind != "block-delta":
            return
        fields = delta.get("fields")
        args = fields.get("args") if isinstance(fields, dict) else None
        if isinstance(args, str) and args:
            key = (namespace, payload.get("index"))
            self._arg_chars[key] = max(self._arg_chars.get(key, 0), len(args))

    def _take_output_detail(self, event: dict) -> str | None:
        """取走这个 namespace 的产出明细并清零；没有任何增量的返回 ``None``。

        **必须每次都取走**（哪怕这次调用小到不记日志）：不清的话，一串小调用的增量会
        攒到后面某个大调用头上，那一行就成了假账。
        """
        namespace = namespace_of(event)
        text_chars, reasoning_chars = self._delta_chars.pop(namespace, [0, 0])
        # 工具参数**按 block 相加**：一次消息里可以有多个工具调用（实测一轮里三个并行
        # read_file/grep），每个 block 自己取累加值的最大值（它的 args 是累加值），
        # 但不同 block 是不同次调用，必须加总 —— 取全局最大值会漏掉并行的那些。
        arg_chars = 0
        for key in [k for k in self._arg_chars if k[0] == namespace]:
            arg_chars += self._arg_chars.pop(key)
        if not (text_chars or reasoning_chars or arg_chars):
            return None
        parts = [f"可见正文 {text_chars} 字", f"思考 {reasoning_chars} 字"]
        if arg_chars:
            parts.append(f"工具参数 {arg_chars} 字")
        usage = (payload_of(event) or {}).get("usage")
        reasoning_tokens = reasoning_tokens_of(usage)
        if reasoning_tokens is not None:
            parts.append(f"网关记的思考 token {reasoning_tokens}")
        return " / ".join(parts)

    def _llm_elapsed(self, event: dict, internal: bool) -> str:
        """这次模型调用的耗时（毫秒）。没有 ``message-start`` 的流（半截日志）返回空串。

        单位统一用毫秒：与「工具完成 ← …ms」同一把尺子，日志里不需要再换单位。
        """
        start = self._llm_starts.pop((namespace_of(event), internal), None)
        if start is None:
            return ""
        return f"，耗时 {(time.perf_counter() - start) * 1000:.0f}ms"

    def usage_snapshot(
        self, *, interrupted: bool = False, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """本轮的 token 账（写进业务库记录 ``extra["usage"]`` 的那份形状）。

        分类**按执行主角**，而不是按模型 —— 模型是路由表的实现细节，用户要看的是
        「钱花在哪个环节」：主控自己、三个子智能体、上下文摘要（中间件内部调用，
        单次就是几万输入，混进主控账里等于把这笔开销藏起来）、意图分类（流外调用，
        由 ``service`` 另外并进来）。

        ``interrupted`` 标这一轮**没跑完**（用户终止 / 守卫中止 / 故障）。中断的轮次
        同样入账 —— 钱是真花了 —— 只是如实标出来，界面上能看出这段数字不完整。

        ``context`` 是上下文压力那一格，由 ``service`` 填（**窗口只有它知道** ——
        按本轮主控形态取模型配置；子智能体的窗口与主控差一个数量级，拿错会得出
        「永远安全」的错结论）。形状见 ``service._turn_context``。
        """
        by_actor: dict[str, dict[str, int]] = {}
        total_in = total_out = 0
        total_calls = 0
        for actor, (inp, outp, calls) in self._usage.items():
            by_actor[actor] = {"input": inp, "output": outp, "calls": calls}
            total_in += inp
            total_out += outp
            total_calls += calls
        snapshot: dict[str, Any] = {
            # ``calls`` 也要给：这一格以前缺，聚合接口里的「合计调用」因此恒为 0
            # （界面只能自己数 ``by_actor``）。账面上三格齐了，读的人不必再自己推。
            "totals": {"input": total_in, "output": total_out, "calls": total_calls},
            "by_actor": by_actor,
            "missing": self._usage_missing,
            "interrupted": interrupted,
        }
        if context is not None:
            snapshot["context"] = context
        elif self._latest_delegate is not None:
            snapshot["latest_delegate"] = self._latest_delegate
        return snapshot

    @property
    def latest_delegate(self) -> tuple[str, int] | None:
        """Return the role and input tokens of the latest measured delegated model call."""
        return self._latest_delegate

    @property
    def peak_input(self) -> int:
        """本轮**主控**单次调用的最大输入 tokens（只做排查用；压力百分比读 ``last_input``）。"""
        return self._main_peak_input

    @property
    def last_input(self) -> int:
        """本轮**主控**最后一次调用的输入 tokens（0 ＝ 没测到）—— 环图用它算压力。

        2026-10-20 用户口径：环图回答「**现在**这条历史有多长」—— 末值天然就是压缩之后的
        真实占用；峰值只增不减，会把已经压下去的历史显示成「还满着」。
        """
        return self._main_last_input

    @property
    def compressions(self) -> int:
        """本轮发生的上下文压缩次数（依据：中间件内部调用出现了几次）。"""
        return self._compressions

    # -- 事件入口 ----------------------------------------------------------
    def on_message(self, event: dict) -> None:
        """消费模型事件，保留流式产出、摘要日志和 token 记账。"""
        name = event_name(event)
        if name == "message-start" and is_internal_call(event):
            self._llm_starts[(namespace_of(event), is_internal_call(event))] = (
                time.perf_counter()
            )
            return
        if name == "content-block-delta":
            self._note_delta(event)
            return
        if name != "message-finish":
            return
        numbers = usage_numbers((payload_of(event) or {}).get("usage"))
        # 产出明细**无条件取走**（顺带清零），只是不一定记 —— 见 ``_take_output_detail``
        detail = self._take_output_detail(event)
        # 中间件内部的调用（目前只见过摘要）单独署名：它是大输入大输出的一次调用，
        # 独立记账，正文仍由 stream 过滤。
        if is_internal_call(event):
            self._accumulate(INTERNAL_ACTOR, numbers)
            self._compressions += 1
            self._log(
                self.actor(event),
                "摘要调用完成：%s%s",
                usage_of(event),
                self._llm_elapsed(event, True),
            )
        else:
            self._accumulate(self.actor(event), numbers)
        # 大调用补一行「产出明细」：输出 1 万 token 而可见正文只有几百字 —— 那 1 万
        # 花在哪（思考？被丢掉的旁白？工具参数？）只有这行能说清。
        if numbers is not None and numbers[1] >= DETAIL_OUTPUT_TOKENS:
            self._log(self.actor(event), "本次产出：%s", detail or "没有收到任何输出增量")
