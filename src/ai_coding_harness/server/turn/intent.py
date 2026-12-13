"""Server 轮次编排：intent。"""


import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from langchain_core.language_models.chat_models import BaseChatModel

from ai_coding_harness.agent.llm import build_classifier_model, intent_mode_for
from ai_coding_harness.agent.turn_state import TurnAccounting
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.server.intent import (
    PREVIOUS_REPLY_CHARS,
    PREVIOUS_REPLY_SLACK,
    IntentDecider,
    IntentDecision,
    build_jev_decider,
    detect_intent,
    tail_excerpt,
)
from ai_coding_harness.session.manager import (
    Session,
)

logger = logging.getLogger(__name__)



@dataclass(slots=True)
class TurnContext:
    history: list[str] = field(default_factory=list)
    previous_reply: str | None = None
    previous_intent: str | None = None
    dialogue: list[dict[str, str]] = field(default_factory=list)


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

    async def choose_task_target(self, session, message, dialogue, *, fallback_model):
        from sqlalchemy import select

        from ai_coding_harness.db.dao.session_repositories import list_bindings
        from ai_coding_harness.db.models import Plan
        from .task_target import select_task_target

        async with self._db.session() as db:
            plans = (await db.execute(
                select(Plan.id, Plan.title, Plan.status).where(
                    Plan.session_id == session.db_id,
                    Plan.status.not_in(("draft", "closed", "superseded")),
                ).order_by(Plan.id.desc()).limit(40)
            )).all()
            repositories = await list_bindings(db, session.db_id)
        model = self._classifier_for(session.user_id) or fallback_model()
        return await select_task_target(
            model, message, dialogue,
            plans=[dict(row._mapping) for row in plans],
            repositories=[{"id": row.id, "alias": row.alias, "url": row.url} for row in repositories],
        )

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

    async def load_context(
        self,
        session: Session,
        *,
        read_history: bool = True,
        read_reply: bool = True,
        read_intent: bool = True,
        read_dialogue: bool = True,
    ) -> TurnContext:
        """Read the requested context, in order, through one database session."""
        context = TurnContext()
        limit = self._settings.intent_history_turns
        if limit <= 0 or not (read_history or read_reply or read_intent or read_dialogue):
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

                if read_history:
                    context.history = await read(dao.recent_user_summaries, "最近用户消息", limit=limit) or []
                if read_reply:
                    raw = await read(
                        dao.latest_assistant_tail, "上一轮助手回复",
                        chars=PREVIOUS_REPLY_CHARS + PREVIOUS_REPLY_SLACK,
                    )
                    context.previous_reply = tail_excerpt(raw) if raw else None
                if read_intent:
                    context.previous_intent = await read(dao.latest_assistant_intent, "上一轮意图")
                if read_dialogue:
                    rows = await read(dao.recent_dialogue, "最近对话", rounds=limit) or []
                    context.dialogue = [{"role": role, "content": content} for role, content in rows]
        except Exception:
            logger.exception("读取轮前上下文时数据库会话失败（分类将使用已读取的上下文）")
        return context


    async def detect(
        self,
        message: str,
        history: Sequence[str],
        previous_reply: str | None = None,
        previous_intent: str | None = None,
        dialogue: Sequence[Mapping[str, str]] = (),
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
            history=history,
            jev=self._jev_for(user_id) if mode == "jev" else None,
            model=self._classifier_for(user_id) if mode == "llm" else None,
            timeout=self._settings.intent_timeout_seconds,
            usage=accounting.intent_usage,
            previous_reply=previous_reply,
            previous_intent=previous_intent,
            dialogue=dialogue,
            allowed_intents=allowed_intents,
            # 意图识别走哪一关：jev（三关，默认）/ llm（三关，不碰 JEV）—— 见 intent.detect_intent
            mode=mode,
        )

    async def rejudge(
        self,
        message: str,
        history: Sequence[str],
        *,
        accounting: TurnAccounting,
        session: Session | None = None,
        previous_reply: str | None = None,
        previous_intent: str | None = None,
        dialogue: Sequence[Mapping[str, str]] | None = None,
        allowed_intents: Sequence[str] | None = None,
    ) -> IntentDecision:
        """跳过口令层重判一次意图（``handoffTask`` 用，签名与它约定好）。

        与 ``detect`` 只差 ``force_llm=True``：智能体自述做不了时，要纠正的
        往往正是口令层（一句「实施」就把意图钉死），所以这一层不看关键字。模型不可用
        仍是回落，来源会标 ``fallback`` —— 调用方（工具）据此拒绝交接。

        用量并进**同一个**累加器：这是同一轮里为判定花的第二笔钱，界面按「意图分类」
        一类汇总，不需要在账上再拆一层。

        ``session`` / ``previous_reply`` 是给 ``handoffTask`` 那条路用的：回调契约是
        ``(message, history)`` 两个参数（工具那边不认别的），所以在 ``chat()`` 里用
        ``partial`` 先把这两样绑好 —— 重判同样要知道「用户在回答哪个问题」。
        ``session`` 缺省（单测直接调）就只带用户消息，与老行为一致。
        """
        if session is not None:
            context = await self.load_context(
                session,
                read_history=False,
                read_reply=previous_reply is None,
                read_intent=previous_intent is None,
                read_dialogue=dialogue is None,
            )
            if previous_reply is None:
                previous_reply = context.previous_reply
            if previous_intent is None:
                previous_intent = context.previous_intent
            if dialogue is None:
                dialogue = context.dialogue
        user_id = getattr(session, "user_id", None) if session is not None else None
        return await detect_intent(
            message,
            history=history,
            # force_llm 代表智能体主动重判，固定只走大模型，不初始化 JEV。
            jev=None,
            model=self._classifier_for(user_id),
            timeout=self._settings.intent_timeout_seconds,
            force_llm=True,
            usage=accounting.intent_usage,
            previous_reply=previous_reply,
            previous_intent=previous_intent,
            dialogue=dialogue or (),
            allowed_intents=allowed_intents,
            mode=intent_mode_for(self._settings, user_id),
        )
