"""请求级 trace_id 与会话级 session_id（contextvar），把日志串起来。

两个维度各管一段：

- ``trace_id``：**一次请求**。接口日志与智能体日志靠它串成一条；
- ``session_id``：会话 public_id，用于在各进程的后台日志中定位同一会话。
"""

from __future__ import annotations

import uuid
from contextvars import ContextVar, Token

_trace_id: ContextVar[str] = ContextVar("trace_id", default="-")
_session_id: ContextVar[str] = ContextVar("session_id", default="-")


def new_trace_id() -> str:
    """生成一个新的 trace_id。"""
    return uuid.uuid4().hex[:12]


def set_trace_id(trace_id: str) -> Token[str]:
    """设置当前上下文的 trace_id，返回用于恢复的 token。"""
    return _trace_id.set(trace_id)


def reset_trace_id(token: Token[str]) -> None:
    _trace_id.reset(token)


def get_trace_id() -> str:
    """取当前 trace_id（无上下文时为 '-'）。"""
    return _trace_id.get()


def set_session_id(session_id: str) -> Token[str]:
    """设置当前上下文的会话 id（``public_id``），返回用于恢复的 token。

    Gateway 在会话请求中设置；Worker 在执行队列任务时设置。新建的异步任务会继承当前上下文。
    """
    return _session_id.set(session_id)


def reset_session_id(token: Token[str]) -> None:
    _session_id.reset(token)


def get_session_id() -> str:
    """取当前会话 id（无上下文时为 '-'）。"""
    return _session_id.get()
