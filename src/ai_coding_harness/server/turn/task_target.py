"""Model-selected repository targets. Selection has no tools or side effects."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TaskTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["none", "clarify", "execute_plan", "resume_plan", "deliver_plan", "resume_pr"]
    plan_id: int | None = Field(default=None, gt=0)
    pr_number: int | None = Field(default=None, gt=0)
    session_repo_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_target(self):
        if self.action.endswith("_plan"):
            if self.plan_id is None or self.pr_number is not None:
                raise ValueError("plan target requires exactly one plan ID")
        elif self.action == "resume_pr":
            if self.pr_number is None or self.plan_id is not None:
                raise ValueError("PR target requires exactly one PR number")
        elif any(value is not None for value in (self.plan_id, self.pr_number, self.session_repo_id)):
            raise ValueError("no target can be specified for this action")
        return self


async def select_task_target(model, message: str, dialogue, *, plans, repositories) -> TaskTarget:
    result = await model.ainvoke([
        {"role": "system", "content": (
            "只输出一个 JSON 对象，字段 action、plan_id、pr_number、session_repo_id。"
            "依据本轮用户要求选目标，不执行工具，不扩大授权。仅查阅、讨论、规划或直接编码选 none。"
            "用户明确开始实施已确认范围时选 execute_plan；明确续跑选 resume_plan；"
            "仅要求给已有方案提交、推送或建 PR 选 deliver_plan，不推断重新实施。"
            "明确修改或续接现有 PR 选 resume_pr；多个目标或仓库不明确选 clarify。"
            "方案 ID 取本会话候选；仓库 ID 取本会话绑定 ID；不要凭空填 ID。"
            "只在用户明确指定或上下文唯一明确时选择目标，无值的字段省略。"
        )},
        {"role": "user", "content": json.dumps({
            "current_message": message,
            "recent_dialogue": list(dialogue)[-8:],
            "plans": plans,
            "repositories": repositories,
        }, ensure_ascii=False)},
    ])
    raw = result.text.strip()
    if raw.startswith("```json") and raw.endswith("```"):
        raw = raw[7:-3].strip()
    return TaskTarget.model_validate_json(raw)
