"""Log context is preserved in local Gateway and Agent log files."""

import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.observability.context import reset_session_id, set_session_id
from ai_coding_harness.observability.logging import setup_logging
from tests.session_cache_fake import StubSessionCache

SESSION = "78780d7a-91f4-498c-bdcf-5f55a8190f11"
TOKEN = "glpat-abcdefghijklmnopqrst"


def _session() -> Any:
    return SimpleNamespace(
        public_id=SESSION,
        db_id=1,
        repo=RepoSpec(owner="acme", repo="demo", token=TOKEN, platform=Platform.GITEE),
        repo_url="https://gitee.com/acme/demo.git",
    )


async def test_resolve_session_marks_the_log_context() -> None:
    """会话 id 是在 ``resolve_session`` 里设的（每个会话级请求的必经点）。

    设置点放这儿而不是 ``service.chat``：连 ``/workspace`` 触发的 provisioning 也算这个
    会话的日志；``WorkerRunHub`` 起的那一轮跑在 ``create_task`` 里，会把这个上下文复制过去。
    """
    from ai_coding_harness.api.session_lookup import resolve_session
    from ai_coding_harness.observability.context import get_session_id

    app = SimpleNamespace(state=SimpleNamespace(session_cache=StubSessionCache({SESSION: _session()})))

    assert get_session_id() == "-", "没有上下文时是占位符，不是空串"
    await resolve_session(SimpleNamespace(app=app), SESSION)
    assert get_session_id() == SESSION


@pytest.fixture
def logs(tmp_path: Path) -> Any:
    """真实 ``setup_logging``（落到 tmp_path），结束后复原根 logger。"""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    settings = Settings(_env_file=None, log_dir=str(tmp_path))
    try:
        setup_logging(settings)
        yield settings, tmp_path
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)


def test_every_line_carries_the_session_slot(logs) -> None:
    """地基：设置了会话 id 之后，落盘的每一行都带 ``[<会话id>]``。

    没有它，按会话筛日志只能捞到 ``public_id=`` 那 3% 的行（工具调用 / LLM 调用都不带）。
    """
    _settings, tmp_path = logs

    token = set_session_id(SESSION)
    try:
        logging.getLogger("ai_coding_harness.server.service").info("带会话 id 的一行")
    finally:
        reset_session_id(token)
    # 没有上下文时是 `-`（不是缺格）
    logging.getLogger("ai_coding_harness.server.service").info("没有会话上下文的一行")

    text = (tmp_path / "agent.log").read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if "的一行" in ln]
    assert len(lines) == 2
    # 三格上下文的顺序：[trace_id] [session_id] [agent]
    assert re.match(
        rf"^\d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d \[INFO\] \[[^\]]+\] \[{SESSION}\] \[-\] "
        r"ai_coding_harness\.server\.service:",
        lines[0],
    ), lines[0]
    assert "[-]" in lines[1], lines[1]
