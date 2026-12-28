"""First-use repository memory. The caller's workspace and task stay untouched."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from langgraph.store.postgres.aio import AsyncPostgresStore
from sqlalchemy import select

from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE, memory_store_key
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import AgentSession, RepositoryIdentity, SessionRepository
from ai_coding_harness.safety.credential_pii import credential_terms

from .memory_draft import generate_documents, publish_documents, render_documents
from .memory_snapshot import _SHA, read_snapshot

logger = logging.getLogger(__name__)


async def _has_access(db, session, binding, *, lock=False):
    query = (
        select(SessionRepository.id)
        .join(AgentSession, AgentSession.id == SessionRepository.session_id)
        .join(RepositoryIdentity, RepositoryIdentity.id == SessionRepository.repository_id)
        .where(
            AgentSession.id == session.db_id, AgentSession.user_id == session.user_id,
            AgentSession.status == "active", SessionRepository.id == binding.id,
            SessionRepository.repository_id == binding.repository_id,
            RepositoryIdentity.platform == binding.platform,
            RepositoryIdentity.owner_key == binding.owner, RepositoryIdentity.name_key == binding.name,
        )
    )
    return await db.scalar(query.with_for_update(read=True) if lock else query) is not None


async def _covered_pulls(sandbox, directory, commit, pulls):
    # Only acknowledge merges demonstrably present in this frozen snapshot.
    candidates = {p.id: p.merge_commit_sha for p in pulls if _SHA.fullmatch(p.merge_commit_sha or "")}
    covered = []
    ids = list(candidates)
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        script = f"cd {shlex.quote(str(directory))} || exit 1\n" + "".join(
            f"if git merge-base --is-ancestor {candidates[i]} {commit} 2>/dev/null; then echo {i}; fi\n"
            for i in batch
        )
        result = await sandbox.run(script, timeout=timedelta(seconds=20))
        if result.exit_code == 0:
            found = set(result.stdout.splitlines())
            covered.extend(i for i in batch if str(i) in found)
    return tuple(covered)


class RepositoryMemoryService:
    def __init__(self, *, database, store, workspaces, model_for, settings_for):
        self.database = database
        self.store = store
        self.workspaces = workspaces
        self.model_for = model_for
        self.settings_for = settings_for

    async def ensure_initialized(self, session, runtime, role: str) -> str:
        """Run outside the parent LangGraph callback, conversation and tool contexts."""
        try:
            async with asyncio.timeout(self.settings_for(session).model_primary_timeout_seconds):
                return await asyncio.create_task(
                    self._initialize(session, runtime, role), context=contextvars.Context(),
                )
        except Exception as exc:  # noqa: BLE001 - optional enrichment must not abort the turn
            # Model and sandbox exceptions may contain repository or credential data.
            logger.warning("memory_init unavailable: %s", type(exc).__name__)
            return "unavailable"

    async def _initialize(self, session, runtime, role):
        binding = session.target_binding
        if not binding or not session.user_id or not session.repo:
            return "unavailable"
        rid = binding.repository_id
        settings = self.settings_for(session)
        repo = session.repo
        configured = settings.default_branch_for(repo.platform).strip()
        if session.runtime_settings and session.runtime_settings.user_id != session.user_id:
            return "unavailable"
        async with self.database.session() as db:
            if not await _has_access(db, session, binding):
                return "unavailable"
            state = await dao.get_memory_state(db, repository_id=rid)
        base, commit = configured, None
        if not base:
            base, commit = await self.workspaces.resolve_repository_base(session, runtime)
        if state and state.base_ref != base and state.config_user_id != session.user_id:
            return "conflict"
        index = memory_store_key(repo.platform.value, repo.owner, repo.repo)
        if state and state.base_ref == base and state.commit_sha:
            item = await self.store.aget(MEMORIES_NAMESPACE, index)
            if item and item.value.get("content"):
                return "ready"
        if commit is None:
            base, commit = await self.workspaces.resolve_repository_base(session, runtime)

        timeout = settings.model_primary_timeout_seconds
        async with self.database.session() as db:
            row = await dao.ensure_memory_base(db, repository_id=rid, user_id=session.user_id, base_ref=base)
            if row.status in ("initializing", "refreshing"):
                if row.updated_at > datetime.now(UTC) - timedelta(seconds=timeout + 60):
                    return "busy"
                # Reclaim a worker lost during initialization. Prior results are fenced by version.
                if row.status != "initializing":
                    return "busy"
                await dao.finish_memory_update(db, repository_id=rid, version=row.version)
            if row.commit_sha and (not state or not state.commit_sha or state.version != row.version):
                return "ready"
            version = await dao.begin_memory_update(db, repository_id=rid, base_ref=base, version=row.version)
            pending = await dao.pending_memory_pulls(db, repository_id=rid)
        try:
            async with asyncio.timeout(timeout):
                directory = PurePosixPath(settings.sandbox_project_dir) / binding.checkout_subdir
                model = self.model_for(role, session.user_id)
                terms = credential_terms(settings, repo)
                snapshot = await read_snapshot(runtime.sandbox, directory, commit, model, terms)
                docs = await generate_documents(model, snapshot, terms)
                files = await render_documents(repo, docs, commit)
                covered = await _covered_pulls(runtime.sandbox, directory, commit, pending)
                async with self.database.session() as db:
                    if not await _has_access(db, session, binding, lock=True):
                        raise ValueError("仓库授权已变化。")
                    await dao.finish_memory_update(
                        db, repository_id=rid, version=version, commit_sha=commit, covered_pull_ids=covered,
                    )
                    # Join the ORM transaction when Store and business data share Postgres.
                    store = self.store
                    if (isinstance(store, AsyncPostgresStore)
                            and settings.resolved_database_url == settings.postgres_async_url):
                        connection = await db.connection()
                        raw = await connection.get_raw_connection()
                        store = AsyncPostgresStore(raw.driver_connection)
                    await publish_documents(store, files, version)
                return "ready"
        except (Exception, asyncio.CancelledError):
            async with self.database.session() as db:
                row = await dao.get_memory_state(db, repository_id=rid, lock=True)
                if row and row.version == version and row.status in ("initializing", "refreshing"):
                    await dao.finish_memory_update(db, repository_id=rid, version=version)
            raise
