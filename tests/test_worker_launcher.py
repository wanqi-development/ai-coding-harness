import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from ai_coding_harness import worker_main


@pytest.mark.asyncio
async def test_worker_readiness_and_shutdown_files(tmp_path, monkeypatch):
    ready_file = tmp_path / "ready"
    shutdown_file = tmp_path / "shutdown"
    monkeypatch.setenv("HARNESS_WORKER_READY_FILE", str(ready_file))
    monkeypatch.setenv("HARNESS_WORKER_SHUTDOWN_FILE", str(shutdown_file))
    settings = object()
    prepared = asyncio.Event()
    stopped = asyncio.Event()

    class Queue:
        async def prepare(self):
            prepared.set()

    runtime = SimpleNamespace(
        runs=object(), run_jobs=Queue(), database=object(),
        manager=object(), session_cache=object(),
    )

    @asynccontextmanager
    async def open_runtime(_settings):
        yield runtime

    class Worker:
        def __init__(self, **kwargs):
            pass

        async def run(self, stop):
            assert prepared.is_set()
            assert ready_file.read_text(encoding="utf-8") == "ready"
            shutdown_file.write_text("stop", encoding="utf-8")
            await asyncio.wait_for(stop.wait(), timeout=2)
            stopped.set()

    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_main, "open_worker_runtime", open_runtime)
    monkeypatch.setattr(worker_main, "AgentWorker", Worker)
    await worker_main.serve_worker()
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_worker_does_not_report_ready_when_queue_preparation_fails(tmp_path, monkeypatch):
    ready_file = tmp_path / "ready"
    monkeypatch.setenv("HARNESS_WORKER_READY_FILE", str(ready_file))

    class Queue:
        async def prepare(self):
            raise RuntimeError("Redis unavailable")

    runtime = SimpleNamespace(
        runs=object(), run_jobs=Queue(), database=object(),
        manager=object(), session_cache=object(),
    )

    @asynccontextmanager
    async def open_runtime(_settings):
        yield runtime

    monkeypatch.setattr(worker_main, "get_settings", object)
    monkeypatch.setattr(worker_main, "open_worker_runtime", open_runtime)
    monkeypatch.setattr(worker_main, "AgentWorker", lambda **kwargs: object())
    with pytest.raises(RuntimeError, match="Redis unavailable"):
        await worker_main.serve_worker()
    assert not ready_file.exists()


@pytest.mark.asyncio
async def test_worker_entrypoint_loads_session_and_executes_job(monkeypatch):
    from unittest.mock import ANY, AsyncMock

    from ai_coding_harness.server.agent_worker import AgentWorker
    from ai_coding_harness.server.run_queue import ChatJob

    settings = SimpleNamespace(agent_worker_concurrency=1, run_poll_interval_seconds=0.01)
    session = SimpleNamespace(public_id="session-1")
    job = ChatJob(message_id="1-1", session_id=session.public_id, message="hello", run_id="turn", execution_id="exec")
    queue = SimpleNamespace(prepare=AsyncMock(), ack=AsyncMock(), touch=AsyncMock())
    runs = SimpleNamespace(execute_job=AsyncMock(), wait=AsyncMock(), fail_external_run=AsyncMock())

    from tests.memory_run_store import MemoryRunLock

    runs.execution_lock = MemoryRunLock()

    @asynccontextmanager
    async def database_session():
        yield SimpleNamespace(
            scalar=AsyncMock(side_effect=[SimpleNamespace(id=1, status="active"), "exec"]),
            get=AsyncMock(return_value=SimpleNamespace(session_id=1, run_id="turn", execution_type="chat", status="queued")),
        )

    runtime = SimpleNamespace(
        runs=runs, run_jobs=queue,
        database=SimpleNamespace(session=database_session),
        manager=object(), session_cache=object(),
    )
    loaded = []

    async def load_session(*, settings, database, cache, public_id):
        loaded.append((settings, database, cache, public_id))
        return session

    @asynccontextmanager
    async def open_runtime(_settings):
        yield runtime

    class SingleJobWorker(AgentWorker):
        async def run(self, stop):
            await self._execute(job, asyncio.Semaphore(0))

    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_main, "open_worker_runtime", open_runtime)
    monkeypatch.setattr(worker_main, "load_worker_session", load_session)
    monkeypatch.setattr(worker_main, "refresh_models", AsyncMock())
    monkeypatch.setattr(worker_main, "AgentWorker", SingleJobWorker)

    await worker_main.serve_worker()

    assert loaded == [(settings, runtime.database, runtime.session_cache, session.public_id)]
    runs.execute_job.assert_awaited_once_with(session, job, finalize=ANY)
    runs.wait.assert_awaited_once_with(session.public_id)
    runs.fail_external_run.assert_not_awaited()
    queue.ack.assert_awaited_once_with(session_id=session.public_id, message_id="1-1", execution_id="exec")

@pytest.mark.asyncio
async def test_worker_logs_record_each_session_and_restore_context(tmp_path):
    import logging
    from unittest.mock import AsyncMock

    from ai_coding_harness.config import Settings
    from ai_coding_harness.observability.context import (
        get_session_id,
        reset_session_id,
        set_session_id,
    )
    from ai_coding_harness.observability.logging import _DATEFMT, _FORMAT, _TraceIdFilter
    from ai_coding_harness.server.agent_worker import AgentWorker
    from tests.memory_run_store import MemoryRunLock
    from tests.postgres_database import PostgresTestDatabase, postgres_url
    from tests.run_fakes import chat_job
    from tests.test_distributed_runs import _stage

    path = tmp_path / "worker.log"
    log = logging.getLogger("test.worker.session-context")
    previous = log.level
    log.setLevel(logging.INFO)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.addFilter(_TraceIdFilter())
    handler.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
    log.addHandler(handler)
    queue = SimpleNamespace(ack=AsyncMock())
    session_id = "78780d7a-91f4-498c-bdcf-5f55a8190f11"
    other_id = "11111111-2222-3333-4444-555555555555"

    class Runs:
        execution_lock = MemoryRunLock()

        async def execute_job(self, _session, job, *, finalize):
            async def agent_task():
                await asyncio.sleep(0)
                log.info("model call: %s", job.message)
                log.info("tool completed: %s", job.message)
                await finalize("completed")

            self.task = asyncio.create_task(agent_task())

        async def wait(self, _session_id):
            await self.task

    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    worker = AgentWorker(
        settings=SimpleNamespace(), database=database,
        runs=Runs(),
        queue=queue,
        session_loader=AsyncMock(return_value=object()),
    )
    outer = set_session_id("outer-session")
    try:
        for sid, message in [(session_id, "target"), (other_id, "unrelated")]:
            job = chat_job(sid, message)
            await _stage(database, job)
            await worker._execute(job, asyncio.Semaphore(0))
            assert get_session_id() == "outer-session"
    finally:
        await database.dispose()
        log.removeHandler(handler)
        log.setLevel(previous)
        reset_session_id(outer)
        handler.close()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    for line, expected_id, message in zip(
        lines,
        (session_id, session_id, other_id, other_id),
        ("model call: target", "tool completed: target",
         "model call: unrelated", "tool completed: unrelated"),
        strict=True,
    ):
        assert f"[{expected_id}]" in line
        assert line.endswith(message)
