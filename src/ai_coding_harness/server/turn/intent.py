"""Server 轮次编排：intent。"""


import logging
from contextlib import nullcontext

from langchain_core.language_models.chat_models import BaseChatModel

from ai_coding_harness.agent.llm import build_classifier_model
from ai_coding_harness.agent.tokens.recorder import logical_call
from ai_coding_harness.agent.turn_context import TurnAccounting, TurnRequest
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.safety.credential_pii import (
    credential_detector,
    credential_terms,
    redact_credentials,
)
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.server.intent import (
    IntentDecision,
    detect_intent,
)
from ai_coding_harness.session.manager import (
    Session,
)

logger = logging.getLogger(__name__)



class TurnIntent:
    """Load intent context and own the classifier clients, not per-turn data."""

    def __init__(
        self, *, settings: Settings, database: Database,
    ) -> None:
        self._settings = settings
        self._db = database
        self._classifier: BaseChatModel | None = None
        self._classifiers_by_user: dict[int, BaseChatModel] = {}

    def invalidate_model_cache(self, user_id: int) -> None:
        self._classifiers_by_user.pop(user_id, None)

    def _classifier_for(self, user_id: int | None) -> BaseChatModel | None:
        """分类模型实例；未启用或构建失败时返回 None。"""
        if not self._settings.intent_llm_enabled:
            return None
        if user_id is None:
            if self._classifier is None:
                try:
                    self._classifier = build_classifier_model(self._settings)
                except Exception:
                    logger.exception("意图分类模型构建失败")
                    return None
            return self._classifier
        cached = self._classifiers_by_user.get(user_id)
        if cached is None:
            try:
                cached = build_classifier_model(self._settings, user_id=user_id)
                self._classifiers_by_user[user_id] = cached
            except Exception:
                logger.exception("意图分类模型构建失败")
                return None
        return cached

    async def load_context(self, session: Session, *, terms: tuple[str, ...] | None = None) -> TurnRequest:
        """Read the previous intent and dialogue for the current turn."""
        context = TurnRequest()
        limit = self._settings.intent_history_turns
        if limit <= 0:
            return context

        try:
            async with self._db.session() as db:
                async def read(query, label: str, **kwargs):
                    try:
                        return await query(db, session_id=session.db_id, **kwargs)
                    except Exception:
                        logger.exception("读%s失败（分类将使用其余上下文）", label)
                        # PostgreSQL can mark the transaction failed; clear it before
                        # reading another field using the same session.
                        await db.rollback()
                        return None

                context.previous_intent = await read(dao.latest_assistant_intent, "上一轮意图")
                rows = await read(dao.recent_dialogue, "最近对话", rounds=limit) or []
                for role, content in rows:
                    if role == "failed_progress":
                        if terms is None:
                            terms = credential_terms(self._settings, getattr(session, "repo", None))
                        safe = redact_credentials(redact(content, terms), credential_detector(terms))
                        context.failed_progress = " ".join(safe.split())[:400]
                    else:
                        context.dialogue.append({"role": role, "content": content})
        except Exception:
            logger.exception("读取轮前上下文时数据库会话失败（分类将使用已读取的上下文）")
        return context


    async def detect(
        self, message: str, context: TurnRequest, *, user_id: int | None = None,
        accounting: TurnAccounting,
    ) -> IntentDecision:
        model = self._classifier_for(user_id)
        scope = logical_call("classification") if callable(
            getattr(model, "token_request_preview", None)
        ) else nullcontext()
        dialogue = context.dialogue
        if context.failed_progress:
            dialogue = [*dialogue, {"role": "failed_progress", "content": context.failed_progress}]
        with scope:
            return await detect_intent(
                message, model=model,
                timeout=self._settings.intent_timeout_seconds, usage=accounting.intent_usage,
                previous_intent=context.previous_intent, dialogue=dialogue,
            )
