"""Logical-turn work target constraints. Identifiers restrict selection, never grant access."""

import json
import re

from pydantic import BaseModel, ConfigDict, PositiveInt


class BindingError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class TargetScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: PositiveInt | None = None
    review_id: PositiveInt | None = None
    plan_id: PositiveInt | None = None
    pr_number: PositiveInt | None = None
    session_repo_id: PositiveInt | None = None
    operation: str | None = None
    failure: str | None = None

    def check_repository_fallback(self) -> None:
        if self.failure == "UNKNOWN_TARGET" or any((self.task_id, self.plan_id, self.pr_number, self.review_id)):
            raise BindingError("TARGET_MISMATCH", "本轮已有明确目标，不能降级为普通仓库任务。")

    def select(
        self, *, task_id: int | None = None, plan_id: int | None = None,
        pr_number: int | None = None, session_repo_id: int | None = None,
        operation: str | None = None, review_id: int | None = None, message: str = "", relation: str | None = None,
    ) -> None:
        ids = {"task_id": task_id, "plan_id": plan_id, "pr_number": pr_number}
        if self.failure == "UNKNOWN_TARGET":
            raise BindingError("TARGET_MISMATCH", "旧中断缺少失败目标，请在新一轮明确指定任务。")
        if self.review_id is not None and review_id != self.review_id:
            raise BindingError("TARGET_MISMATCH", "不能切换本轮审查目标。")
        if not any((self.task_id, self.plan_id, self.pr_number)):
            # Only explicit user references constrain the first selection. Never parse a tool summary.
            explicit = set(re.findall(r"(?:任务|work[ _]?task)\s*[#＃]\s*([0-9]+)", message, re.IGNORECASE))
            if len(explicit) > 1:
                raise BindingError("TARGET_MISMATCH", "本轮涉及多个任务，请明确唯一目标。")
            if explicit:
                requested = int(explicit.pop())
                if requested <= 0:
                    raise BindingError("TARGET_MISMATCH", "任务编号必须大于零。")
                self.task_id = requested
            elif not review_id and not any(ids.values()) and relation and re.search(r"(?:方案|审查|review|PR)\s*[#＃]\s*\d+", message, re.IGNORECASE):
                raise BindingError("TARGET_MISMATCH", "请先核对已指定的方案、审查或 PR，不能改用普通仓库任务。")
        if any((self.task_id, self.plan_id, self.pr_number)):
            if any(getattr(self, key) != value for key, value in ids.items()) or (
                self.session_repo_id and self.session_repo_id != session_repo_id
                and (session_repo_id is not None or not task_id)
            ):
                raise BindingError("TARGET_MISMATCH", "本轮已有明确工作目标，不能改绑或新建其他任务。")
        elif any(ids.values()):
            self.task_id, self.plan_id, self.pr_number = task_id, plan_id, pr_number
        if review_id is not None:
            self.review_id = review_id
        if any(ids.values()) or review_id is not None:
            self.session_repo_id = self.session_repo_id or session_repo_id
            self.operation = operation

    def error(self, code: str, reason: str) -> str:
        self.failure = code
        return json.dumps({
            "ok": False, "code": code, "reason": reason,
            "target": self.model_dump(exclude_none=True, exclude={"failure"}),
            "next": "核对原目标并更正操作后单独重试 openWorkTask；无法确认时请用户明确目标。"
        }, ensure_ascii=False)
