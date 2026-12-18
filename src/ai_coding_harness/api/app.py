"""Common HTTP routing, independent of how Agent turns are executed."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI

from ai_coding_harness.api.middleware import ApiLogMiddleware
from ai_coding_harness.api.routes import (
    auth,
    chat,
    command_environment,
    health,
    interrupts,
    me,
    model_config,
    repo,
    repository_catalog,
    resources,
    sessions,
    users,
)
from ai_coding_harness.auth.middleware import AuthMiddleware
from ai_coding_harness.config import Settings
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.runtime import Runtime

RuntimeFactory = Callable[[Settings], AbstractAsyncContextManager[Runtime[GatewayRunHub]]]


def create_app(settings: Settings, runtime_factory: RuntimeFactory) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with runtime_factory(settings) as runtime:
            for name, value in vars(runtime).items():
                setattr(app.state, name, value)
            yield

    app = FastAPI(title="ai-coding-harness", lifespan=lifespan)
    app.add_middleware(AuthMiddleware)
    app.add_middleware(ApiLogMiddleware)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(repository_catalog.router)
    app.include_router(command_environment.router)
    app.include_router(me.router)
    app.include_router(sessions.router)
    app.include_router(interrupts.router)
    app.include_router(chat.router)
    app.include_router(repo.router)
    app.include_router(resources.router)
    app.include_router(model_config.router)
    return app
