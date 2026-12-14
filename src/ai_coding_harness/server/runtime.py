"""Shared initialization and shutdown, without an HTTP or queue dependency."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from ai_coding_harness.agent.llm import build_fallback, build_model
from ai_coding_harness.auth.service import AuthService
from ai_coding_harness.auth.user_service import UserAdminService
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.infra.circuit import CircuitStore
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.observability.logging import setup_logging
from ai_coding_harness.observability.tracing import setup_tracing
from ai_coding_harness.server.model_settings import (
    apply_model_endpoints,
    apply_model_providers,
    apply_provider_models,
)
from ai_coding_harness.server.runs import RunAccess
from ai_coding_harness.server.service import HarnessService
from ai_coding_harness.server.session_loader import load_worker_session
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.session.session_cache import SessionSnapshotCache
from ai_coding_harness.session.state import build_checkpointer, build_store, close_persistence
from ai_coding_harness.tools.web_search import build_web_search_tool

logger = logging.getLogger(__name__)


@dataclass
class Runtime:
    settings: Settings
    database: Database
    store: Any
    checkpointer: Any
    manager: SessionManager
    service: HarnessService
    session_cache: SessionSnapshotCache
    runs: RunAccess
    auth_service: AuthService
    user_admin_service: UserAdminService
    redis: Any = None
    run_jobs: Any = None
    intent_jev: Any = None


async def refresh_models(settings: Settings, database: Database) -> None:
    await apply_model_endpoints(settings, database)
    await apply_model_providers(settings, database)
    await apply_provider_models(settings, database)


async def restore_git_approval_timers(runtime: Runtime) -> None:
    try:
        async with runtime.database.session() as db:
            suspended = await dao.sessions_with_git_interrupts(db)
        for public_id in suspended:
            session = await load_worker_session(
                settings=runtime.settings,
                database=runtime.database,
                manager=runtime.manager,
                cache=runtime.session_cache,
                public_id=public_id,
            )
            if session is not None:
                await runtime.runs.pending_git_approval(session)
    except Exception:
        logger.exception("恢复 Git 审批超时调度失败")


@asynccontextmanager
async def open_runtime(
    settings: Settings,
    *,
    make_runs: Callable[[HarnessService], RunAccess],
    session_cache: SessionSnapshotCache,
    circuit_store: CircuitStore | None = None,
    redis: Any = None,
    run_jobs: Any = None,
    worker_log_id: str | None = None,
):
    if worker_log_id is None:
        setup_logging(settings)
    else:
        setup_logging(settings, worker_log_id=worker_log_id)
    setup_tracing(settings)
    async with AsyncExitStack() as stack:
        database = Database(settings)
        stack.push_async_callback(database.dispose)
        await database.prepare()
        store = await build_store(settings)
        stack.push_async_callback(close_persistence, store)
        checkpointer = await build_checkpointer(settings)
        stack.push_async_callback(close_persistence, checkpointer)
        await refresh_models(settings, database)
        manager = SessionManager(
            settings=settings,
            model_for=lambda role, user_id: build_model(settings, role=role, user_id=user_id),
            fallback_for=lambda role, user_id: build_fallback(settings, role=role, user_id=user_id),
            skill_model_for=lambda role, user_id: build_model(
                settings, role=role, user_id=user_id, use_sdk_retries=True
            ),
            web_search_tool=build_web_search_tool(settings),
            store=store,
            checkpointer=checkpointer,
            database=database,
            circuit_store=circuit_store,
            temporary_credentials=TemporaryCredentials(redis, settings) if redis is not None else None,
        )
        stack.push_async_callback(manager.close_local_runtimes)
        service = HarnessService(
            settings=settings, manager=manager, database=database, intent_jev=None,
        )
        stack.push_async_callback(service.aclose)
        runs = make_runs(service)
        stack.push_async_callback(runs.shutdown)
        runtime = Runtime(
            settings=settings, database=database, store=store, checkpointer=checkpointer,
            manager=manager, service=service, session_cache=session_cache, runs=runs,
            auth_service=AuthService(settings=settings, database=database),
            user_admin_service=UserAdminService(database=database),
            redis=redis, run_jobs=run_jobs,
        )
        await restore_git_approval_timers(runtime)
        yield runtime
