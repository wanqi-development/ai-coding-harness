import asyncio

import pytest

from ai_coding_harness.agent.turn_context import directory_for_sandbox
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from tests.turn_context import turn_context


@pytest.mark.parametrize("evict", [True, False])
async def test_inflight_resource_survives_cache_change(evict):
    turn = turn_context()
    key = (1, 2)
    sandbox = object()
    task = TaskContext(3, 2, "/original", task_id=1)
    session, workspace = object(), Workspace(sandbox, object(), task)
    turn.resources[key] = session, workspace
    barrier = asyncio.Barrier(2)

    async def reader():
        with turn.use_resource(key):
            await barrier.wait()
            await barrier.wait()
            assert turn.session is session and turn.workspace is workspace
            assert directory_for_sandbox(sandbox) == "/original"
            receipt = Workspace(sandbox, object(), task)
            turn.bind_workspace(session, receipt)
            assert turn.workspace is receipt
        assert directory_for_sandbox(sandbox) is None

    async def refresh():
        await barrier.wait()
        turn.resources.pop(key)
        if not evict:
            turn.resources[key] = object(), Workspace(sandbox, object(), TaskContext(3, 2, "/new", task_id=1))
        await barrier.wait()

    await asyncio.wait_for(asyncio.gather(reader(), refresh()), 5)
    if evict:
        assert key not in turn.resources
    else:
        assert turn.resources[key][1].task.repo_dir == "/new"
