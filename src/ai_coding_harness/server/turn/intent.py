"""Server 轮次编排：intent。"""


import logging
from collections.abc import Sequence

from langchain_core.language_models.chat_models import BaseChatModel

from ai_coding_harness.agent.llm import build_classifier_model, intent_mode_for
from ai_coding_harness.agent.turn_state import TurnAccounting, TurnContext
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.server.intent import (
    IntentDecider,
    IntentDecision,
    build_jev_decider,
    detect_intent,
)
from ai_coding_harness.session.manager import (
    Session,
)

logger = logging.getLogger(__name__)



class TurnIntent:
    """Load intent context and own the classifier clients, not per-turn data."""

    def __init__(
        self, *, settings: Settings, database: Database, intent_jev: IntentDecider | None = None,
    ) -> None:
        self._settings = settings
        self._db = database
        self._intent_jev = intent_jev
        self._intent_jev_by_user: dict[int, IntentDecider] = {}
        self._classifier: BaseChatModel | None = None
        self._classifiers_by_user: dict[int, BaseChatModel] = {}

    async def aclose(self) -> None:
        """Release per-user JEV clients and the shared decider."""
        deciders = list(self._intent_jev_by_user.values())
        if self._intent_jev is not None:
            deciders.append(self._intent_jev)
        seen: set[int] = set()
        for decider in deciders:
            if id(decider) not in seen:
                seen.add(id(decider))
                close = getattr(decider, "aclose", None)
                if close is not None:
                    await close()
        self._intent_jev_by_user.clear()

    async def invalidate_model_cache(self, user_id: int) -> None:
        self._classifiers_by_user.pop(user_id, None)
        decider = self._intent_jev_by_user.pop(user_id, None)
        if decider is not None:
            await decider.aclose()

    def _classifier_for(self, user_id: int | None) -> BaseChatModel | None:
        """分类模型实例；未启用或构建失败时返回 None（退回纯关键字判定）。"""
        if not self._settings.intent_llm_enabled:
            return None
        if user_id is None:
            if self._classifier is None:
                try:
                    self._classifier = build_classifier_model(self._settings)
                except Exception:
                    logger.exception("意图分类模型构建失败，退回关键字判定")
                    return None
            return self._classifier
        cached = self._classifiers_by_user.get(user_id)
        if cached is None:
            try:
                cached = build_classifier_model(self._settings, user_id=user_id)
                self._classifiers_by_user[user_id] = cached
            except Exception:
                logger.exception("意图分类模型构建失败，退回关键字判定")
                return None
        return cached

    def _jev_for(self, user_id: int | None):
        if self._intent_jev is not None:
            return self._intent_jev
        if user_id is None:
            return None
        cached = self._intent_jev_by_user.get(user_id)
        if cached is None:
            cached = build_jev_decider(self._settings, user_id=user_id)
            if cached is not None:
                self._intent_jev_by_user[user_id] = cached
        return cached

    async def load_context(self, session: Session) -> TurnContext:
        """Read the previous intent and dialogue for the current turn."""
        context = TurnContext()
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
                context.dialogue = [{"role": role, "content": content} for role, content in rows]
        except Exception:
            logger.exception("读取轮前上下文时数据库会话失败（分类将使用已读取的上下文）")
        return context


    async def detect(
        self,
        message: str,
        context: TurnContext,
        allowed_intents: Sequence[str] | None = None,
        user_id: int | None = None,
        *,
        accounting: TurnAccounting,
    ) -> IntentDecision:
        """判定本轮意图：强口令 → 所选 JEV / 大模型；失败转 qa 意图澄清。

        用量记进本轮的累加器（``accounting.intent_usage``）—— 口令层不调模型，命中时那份额
        自然是空的，正是我们想要的「这一轮没为判定花钱」。
        """
        mode = intent_mode_for(self._settings, user_id)
        return await detect_intent(
            message,
            jev=self._jev_for(user_id) if mode == "jev" else None,
            model=self._classifier_for(user_id) if mode == "llm" else None,
            timeout=self._settings.intent_timeout_seconds,
            usage=accounting.intent_usage,
            previous_intent=context.previous_intent,
            dialogue=context.dialogue,
            allowed_intents=allowed_intents,
            # 意图识别走哪一关：jev（三关，默认）/ llm（三关，不碰 JEV）—— 见 intent.detect_intent
            mode=mode,
        )

    async def rejudge(
        self,
        message: str,
        *,
        context: TurnContext,
        accounting: TurnAccounting,
        user_id: int | None = None,
        allowed_intents: Sequence[str] | None = None,
    ) -> IntentDecision:
        """Reclassify a handoff using the original turn context and accounting."""
        return await detect_intent(
            message,
            # force_llm 代表智能体主动重判，固定只走大模型，不初始化 JEV。
            jev=None,
            model=self._classifier_for(user_id),
            timeout=self._settings.intent_timeout_seconds,
            force_llm=True,
            usage=accounting.intent_usage,
            previous_intent=context.previous_intent,
            dialogue=context.dialogue,
            allowed_intents=allowed_intents,
            mode=intent_mode_for(self._settings, user_id),
        )
