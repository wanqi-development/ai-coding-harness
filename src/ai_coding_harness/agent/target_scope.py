"""Logical-turn work target constraints. Identifiers restrict selection, never grant access."""

import json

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
        operation: str | None = None, review_id: int | None = None,
    ) -> None:
        ids = {"task_id": task_id, "plan_id": plan_id, "pr_number": pr_number}
        if self.failure == "UNKNOWN_TARGET":
            raise BindingError("TARGET_MISMATCH", "旧中断缺少失败目标，请在新一轮明确指定任务。")
        if self.review_id is not None and review_id not in (None, self.review_id):
            raise BindingError("TARGET_MISMATCH", "不能切换本轮审查目标。")
        # The main agent selects structured identifiers after interpreting the conversation.
        # Keep an established target fixed across binding failures and retries.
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


async def select_target(database, session, scope: TargetScope, **selection) -> None:
    """Allow alternative identifiers only when persisted relations prove one task."""
    fields = ("task_id", "plan_id", "pr_number")
    previous = {key: getattr(scope, key) for key in fields if getattr(scope, key) is not None}
    incoming = {key: selection.get(key) for key in fields if selection.get(key) is not None}
    if previous and incoming and previous.keys() != incoming.keys():
        from sqlalchemy import select

        from ai_coding_harness.db.models import PullRequest, WorkTask, WorkTaskRepository

        async def resolve(db, values, binding):
            query = select(WorkTaskRepository.task_id, WorkTaskRepository.session_repo_id).join(WorkTaskRepository.task).where(
                WorkTask.session_id == session.db_id, WorkTask.user_id == session.user_id,
            )
            if binding is not None:
                query = query.where(WorkTaskRepository.session_repo_id == binding)
            if "task_id" in values:
                query = query.where(WorkTaskRepository.task_id == values["task_id"])
            elif "plan_id" in values:
                query = query.where(WorkTask.plan_id == values["plan_id"])
            else:
                query = query.join(PullRequest, PullRequest.id == WorkTaskRepository.pull_request_id).where(
                    PullRequest.number == values["pr_number"],
                )
            rows = (await db.execute(query.limit(2))).all()
            if len(rows) != 1:
                raise BindingError("TARGET_MISMATCH", "无法将目标编号关联到唯一任务，请沿用原任务编号。")
            return tuple(rows[0])

        async with database.session() as db:
            old = await resolve(db, previous, scope.session_repo_id)
            new = await resolve(db, incoming, selection.get("session_repo_id") or scope.session_repo_id)
        if old != new:
            raise BindingError("TARGET_MISMATCH", "本轮已有明确工作任务，不能切换到其他任务。")
        # Validate review, repository and legacy recovery constraints before mutating.
        normalized = scope.model_copy(update={"task_id": old[0], "plan_id": None, "pr_number": None})
        selection = {**selection, "task_id": old[0], "plan_id": None, "pr_number": None}
        normalized.select(**selection)
        scope.task_id, scope.plan_id, scope.pr_number = old[0], None, None
    scope.select(**selection)
