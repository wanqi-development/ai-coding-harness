import sys
from contextlib import ExitStack

import pytest

from tests.postgres_database import schema_stack

if sys.platform == "win32":
    from ai_coding_harness.api.serve import selector_loop_factory

    def pytest_asyncio_loop_factories():
        """Windows 端与服务共用 psycopg 支持的事件循环。"""
        return {"selector": selector_loop_factory}


@pytest.fixture
def logical_turn_id():
    from ai_coding_harness.server.output_run_context import current_logical_run

    token = current_logical_run.set("test-turn")
    try:
        yield
    finally:
        current_logical_run.reset(token)


@pytest.fixture(autouse=True)
def database_schemas():
    # Helpers may allocate multiple independent databases in a single test.
    with ExitStack() as stack:
        stack.database_url = None
        token = schema_stack.set(stack)
        try:
            yield
        finally:
            schema_stack.reset(token)
