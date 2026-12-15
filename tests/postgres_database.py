"""Per-test PostgreSQL schemas. Never fall back to application credentials."""

import os
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import make_url

from ai_coding_harness.db import Base, Database

schema_stack: ContextVar[ExitStack] = ContextVar("schema_stack")


@contextmanager
def isolated_schema():
    raw = os.environ.get("TEST_DATABASE_URL")
    if not raw:
        pytest.skip("PostgreSQL integration test requires TEST_DATABASE_URL")
    url = make_url(raw)
    if url.get_backend_name() != "postgresql" or not (url.database or "").endswith("_test"):
        pytest.fail("TEST_DATABASE_URL must name a dedicated PostgreSQL database ending in _test")
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    schema = "harness_" + uuid4().hex
    name = sql.Identifier(schema)
    with psycopg.connect(dsn, autocommit=True) as admin:
        if admin.execute("SELECT current_database()").fetchone()[0] != url.database:
            pytest.fail("Connected database differs from TEST_DATABASE_URL")
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            scoped = url.update_query_dict({"options": f"-csearch_path={schema}"})
            yield scoped.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)
        finally:
            admin.execute("SET lock_timeout = '5s'")
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


def _test_url() -> str:
    stack = schema_stack.get()
    cached = getattr(stack, "database_url", None)
    if cached is None:
        cached = stack.enter_context(isolated_schema())
        stack.database_url = cached
    return cached


def postgres_url() -> str:
    return _test_url()


def postgres_dsn() -> str:
    return _test_url().replace("postgresql+psycopg://", "postgresql://", 1)


class PostgresTestDatabase(Database):
    async def prepare(self):
        async with self._engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
