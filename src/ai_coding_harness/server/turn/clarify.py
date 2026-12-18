"""Server 轮次编排：clarify。"""


import logging
from collections.abc import Mapping, Sequence
from typing import Any

from ai_coding_harness.agent.clarification import CLARIFY_INTENTS
from ai_coding_harness.db import Database, dao
from ai_coding_harness.session.manager import (
    Session,
)

logger = logging.getLogger(__name__)



class TurnClarifications:
    """Read and update the structured clarification for a session."""

    def __init__(self, *, database: Database) -> None:
        self._db = database

    @staticmethod
    def _clarification_steps(row: Any) -> list[dict[str, Any]]:
        """把旧版单题记录和新版 steps 统一成步骤列表。"""
        steps = getattr(row, "steps", None)
        if isinstance(steps, list) and steps:
            return [step for step in steps if isinstance(step, dict)]
        options = row.options if isinstance(row.options, list) else []
        return [
            {
                "id": "intent",
                "question": getattr(row, "question", "") or "请选择下一步",
                "options": options,
            }
        ]

    async def pending_clarification(self, session: Session) -> dict[str, Any] | None:
        """取当前会话的待澄清状态（刷新页面时前端据此恢复弹窗）。"""
        try:
            async with self._db.session() as db:
                row = await dao.get_clarification(db, session_id=session.db_id)
        except Exception:
            logger.exception("读待澄清状态失败（按没有处理）")
            return None
        if row is None:
            return None
        steps = self._clarification_steps(row)
        return {
            "id": row.id,
            "question": row.question,
            "options": row.options or [],
            "steps": steps,
            "allow_other": True,
        }

    async def clear(self, session: Session) -> None:
        """任何普通用户消息到达时调用：旧澄清立刻失效。"""
        try:
            async with self._db.session() as db:
                await dao.delete_clarification(db, session_id=session.db_id)
        except Exception:
            logger.exception("清理待澄清状态失败（不影响本轮）")

    async def consume(
        self,
        session: Session,
        *,
        clarification_id: str,
        legacy_choice: int | str | None = None,
        answers: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[str, str | None, str] | None:
        """返回补充后原话、绑定意图（首步自填时为空）和回答摘要。"""
        try:
            async with self._db.session() as db:
                row = await dao.get_clarification(db, session_id=session.db_id)
                if row is None or row.id != clarification_id:
                    if row is not None:
                        await dao.delete_clarification(db, session_id=session.db_id)
                    return None
                steps = self._clarification_steps(row)
                picked = self._pick_clarification_answers(
                    steps, legacy_choice=legacy_choice, answers=answers
                )
                await dao.delete_clarification(db, session_id=session.db_id)
                if not picked:
                    return None
                first_option = picked[0][1]
                intent = None if first_option is None else str(first_option.get("intent") or "").strip()
                if first_option is not None and intent not in CLARIFY_INTENTS:
                    return None
                labels = [
                    other if option is None else str(option.get("label") or "未命名选项")
                    for other, option in picked
                ]
                message = row.original_message
                if answers:
                    lines = [message, "", "用户在澄清弹窗中的选择："]
                    for step, label in zip(steps, labels, strict=True):
                        question = step.get("question") or step.get("id") or ""
                        lines.append(f"- {question}：{label}")
                    message = "\n".join(lines)
                return message, intent, " / ".join(labels)
        except Exception:
            logger.exception("消费待澄清状态失败")
            return None

    def _pick_clarification_answers(
        self,
        steps: list[dict[str, Any]],
        *,
        legacy_choice: int | str | None,
        answers: Sequence[Mapping[str, Any]] | None,
    ) -> list[tuple[str, dict[str, Any] | None]] | None:
        """按步骤顺序返回自填文本或绑定选项。"""
        if not answers:
            if legacy_choice is None or len(steps) != 1:
                return None
            options = steps[0].get("options")
            if not isinstance(options, list):
                return None
            index = self._choice_index(options, legacy_choice)
            if index is None:
                return None
            return [("", options[index])]

        by_step = {
            str(answer.get("step_id") or ""): answer
            for answer in answers
            if isinstance(answer, Mapping)
        }
        if len(by_step) != len(answers) or len(by_step) != len(steps):
            return None
        picked = []
        for step in steps:
            step_id = str(step.get("id") or "")
            answer = by_step.pop(step_id, None)
            if not step_id or answer is None:
                return None
            other = answer.get("other")
            choice = answer.get("choice")
            if other is not None:
                if choice is not None or not isinstance(other, str) or not (other := other.strip()):
                    return None
                picked.append((other, None))
                continue
            options = step.get("options")
            if (
                type(choice) is not int or not isinstance(options, list)
                or not 0 <= choice < len(options) or not isinstance(options[choice], dict)
            ):
                return None
            picked.append(("", options[choice]))
        return picked

    @staticmethod
    def _choice_index(options: list[Any], choice: Any) -> int | None:
        try:
            index = int(choice)
        except (TypeError, ValueError):
            index = -1
        if 0 <= index < len(options) and isinstance(options[index], dict):
            return index
        wanted = str(choice or "").strip().lower()
        for index, item in enumerate(options):
            if not isinstance(item, dict):
                continue
            if wanted and wanted in {
                str(item.get("intent") or "").strip().lower(),
                str(item.get("value") or "").strip().lower(),
            }:
                return index
        return None

    async def save(
        self,
        session: Session,
        *,
        original_message: str,
        question: str,
        options: list[dict[str, Any]],
        steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """qa 输出解析成功后落库；返回 SSE 帧载荷。"""
        try:
            async with self._db.session() as db:
                row = await dao.save_clarification(
                    db,
                    session_id=session.db_id,
                    original_message=original_message,
                    question=question,
                    options=options,
                    steps=steps,
                )
                return {
                    "id": row.id,
                    "question": row.question,
                    "options": row.options or [],
                    "steps": row.steps or [],
                    "allow_other": True,
                }
        except Exception:
            logger.exception("保存待澄清状态失败（本轮退回普通文本）")
            return None
