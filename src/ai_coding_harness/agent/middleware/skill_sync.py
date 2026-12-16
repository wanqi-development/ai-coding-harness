"""Synchronize the shared sandbox once per turn, before role catalogs are read."""

from __future__ import annotations

import logging

from langchain.agents.middleware import AgentMiddleware
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime

from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.db import Database
from ai_coding_harness.session.skill_drafts import sync_skill_workspace

logger = logging.getLogger(__name__)


class SkillSyncMiddleware(AgentMiddleware, MiddlewareProvider):
    """主智能体负责同步，交接和子智能体复用单轮快照。"""

    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.is_main

    @classmethod
    def build(cls, context: MiddlewareContext) -> SkillSyncMiddleware:
        return cls(context.services.database, context.settings.sandbox_skills_dir)

    def __init__(self, database: Database, root: str) -> None:
        self._database = database
        self._root = root

    async def abefore_agent(self, state: dict, runtime: Runtime[TurnContext]) -> None:
        turn = runtime.context or current_turn()
        if isinstance(turn, TurnContext):
            await self.ensure_synced(turn)

    async def ensure_synced(self, turn: TurnContext, *, resume: bool = False) -> None:
        sandbox = getattr(turn.runtime, "sandbox", None)
        if sandbox is None:
            return
        skills = turn.skills
        async with skills.lock:
            if skills.initialized:
                return
            session = turn.session
            try:
                snapshot = await sync_skill_workspace(
                    self._database, sandbox, session, getattr(session, "request_actor_id", None),
                    published_root=self._root, pinned=skills if resume else None,
                )
            except GraphBubbleUp:
                raise
            except Exception:
                logger.exception("Skill 同步失败，继续执行本轮 session_id=%s", getattr(session, "db_id", None))
                snapshot = SkillSnapshot()
            skills.catalog = snapshot.catalog
            skills.versions = snapshot.versions
            skills.published_versions = snapshot.published_versions
            skills.packages = snapshot.packages
            skills.initialized = True
