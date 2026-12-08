"""Estimate token counts for mixed CJK and Latin context."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import BaseMessage
from langchain_core.messages.utils import count_tokens_approximately

#: 中文口径的「字符 / token」比。上游默认 4.0 是**英文**口径；中文实测 ≈1.6（GLM 上量到
#: 0.45~0.68 token/字）—— 照默认值算会把中文上下文低估约 3 倍，阈值/触发线永远不到
#: （同一个坑上游的压缩线也在踩，见 CHANGELOG 的遗留）。取偏小的值＝估得偏多＝早一点触发。
CJK_CHARS_PER_TOKEN = 1.6

#: 非中文（英文 / 代码 / JSON）的「字符 / token」比。上游那个 4.0 就是这一档的口径；
#: 实测代码约 3.5~4 字符/token，这里取 3.8。
LATIN_CHARS_PER_TOKEN = 3.8

#: 认作「中日韩」的字符范围：CJK 标点、扩展 A、基本区、兼容区，外加全角形。
#: 只用来算**比例**，不追求分词准确 —— 判错几个字符对比例没有可见影响。
_CJK_RE = re.compile("[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def _message_text(message: BaseMessage) -> str:
    """取一条消息里**用于计数**的文本（多模态块只取其中的 text）。"""
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return ""


def effective_chars_per_token(messages: Sequence[BaseMessage]) -> float:
    """按这批消息里**中文所占的比例**折出一个等效的「字符 / token」。

    一个常量喂不了两种文本：中文约 1.6 字符/token，而代码 / 英文约 3.8。上一版统一按 1.6
    算，实测把**代码高估 2.49 倍**（与中文那 2.48 倍几乎一样）—— 这个上下文里绝大部分是
    代码（``read_file`` / ``grep`` / diff），于是压缩的窗口比例**被推歪**，而且歪多少取决于
    当轮的中文/代码配比，调参没有意义。

    按「中文比 / 1.6 + 其余比 / 3.8」取调和，等价于分段计数，但**只折一个系数** ——
    于是仍能复用上游 ``count_tokens_approximately`` 那套账（每条消息的固定开销、工具
    schema、图片按张计），不必自己重写一遍。

    工具 schema 没进比例（它们是 JSON 结构 + 少量中文描述，量级远小于历史消息），按折出来
    的系数一并计 —— 这点偏差是有意的取舍，换来的是不复制上游的序列化逻辑。
    """
    text = "".join(_message_text(message) for message in messages)
    if not text:
        return LATIN_CHARS_PER_TOKEN
    ratio = len(_CJK_RE.findall(text)) / len(text)
    return 1.0 / (ratio / CJK_CHARS_PER_TOKEN + (1.0 - ratio) / LATIN_CHARS_PER_TOKEN)


def context_token_counter(
    messages: Sequence[BaseMessage], *, tools: Sequence[Any] | None = None
) -> int:
    """按**中英混合**口径估 token 数（系数见 ``effective_chars_per_token``）。

    压缩中间件用它估算消息、系统提示和工具 schema 的开销。``tools`` 是上游会传的参（工具 schema 也算上下文），照传下去。
    """
    return count_tokens_approximately(
        messages,
        chars_per_token=effective_chars_per_token(messages),
        tools=tools,
    )
