"""Main-agent tools for one durable code task and its coder submissions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.tools import BaseTool, tool
from sqlalchemy import text

from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import PullRequest
from ai_coding_harness.server.pr_workspace import pull_head, pull_refs
from ai_coding_harness.server.pull_tracking import PullTracker
from ai_coding_harness.tools.context import get_configurable
from ai_coding_harness.tools.delivery import (
    DeliveryContext,
    DeliveryError,
    authorization_source,
    inspect_candidate,
    lock_delivery_scope,
    prepare_delivery,
)
from ai_coding_harness.tools.pr_client import PrLookupError

TASK_RELATION = Literal["same", "new", "unclear"]


@dataclass(frozen=True)
class WorkTaskContext:
    database: Database
    scope: dao.WorkTaskScope
    delivery: DeliveryContext | None = None
    pulls: PullTracker | None = None


def _state() -> TurnState | None:
    state = get_configurable("turn_state")
    return state if isinstance(state, TurnState) else None


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _current(ctx: WorkTaskContext):
    async with ctx.database.session() as db:
        return await dao.active_work_task(db, scope=ctx.scope)


def _task_payload(current) -> dict[str, Any]:
    task, submissions = current
    return dao.work_task_payload(task, submissions)


async def _linked_pull_number(ctx: WorkTaskContext, pull_id: int) -> int | None:
    async with ctx.database.session() as db:
        pull = await db.get(PullRequest, pull_id)
        if pull is not None and (
            pull.platform == ctx.scope.git_platform
            and pull.repo_owner.casefold() == ctx.scope.owner.casefold()
            and pull.repo_name.casefold() == ctx.scope.repo.casefold()
        ):
            return pull.number
    return None


def _pull_branches(raw: dict) -> tuple[str, str]:
    head, _ = pull_head(raw)
    base = raw.get("base")
    destination = str(base.get("ref") or "").strip() if isinstance(base, dict) else ""
    if not head or not destination or head == destination:
        raise PrLookupError(f"PR #{raw.get('number')} 的源分支或目标分支不可用。")
    return head, destination


async def _bind(
    ctx: WorkTaskContext, state: TurnState | None, payload: dict,
    target: tuple[dict, PullRequest] | None,
) -> str:
    if target is not None and ctx.pulls is not None:
        if state is not None:
            state.work_task_id = None
            state.pr_refs = None
        problem = await ctx.pulls.sync_workspace(target[0], target[1].id)
        if problem:
            return problem
        payload.update(pr_number=target[1].number, pr_head_sha=pull_head(target[0])[1])
        if state is not None:
            state.pr_refs = pull_refs(target[0])
    if state is not None:
        state.work_task_id = int(payload["task_id"])
        state.work_task_payload = payload
        if target is None:
            state.pr_refs = None
    return _json(payload)


def build_work_task_tools(ctx: WorkTaskContext) -> list[BaseTool]:
    @tool
    async def getActiveWorkTask() -> str:
        """Read the current non-terminal code task and all coder submissions."""
        current = await _current(ctx)
        if current is None:
            return "当前没有进行中的代码任务。"
        return _json(_task_payload(current))

    @tool
    async def openWorkTask(
        requirement_summary: str,
        relation: TASK_RELATION,
        title: str = "",
        base_ref: str = "",
        pr_number: int | None = None,
    ) -> str:
        """Bind this turn to a code task before dispatching coder.

        For an existing active task use ``same``. For a new request use ``new``;
        a linked PR is refreshed before deciding whether that task has ended.
        To continue a particular PR without an active task, pass its number and
        ``same``. The workspace must be synced before dispatching code changes.
        """
        requirement = requirement_summary.strip()
        if not requirement:
            return "创建/绑定任务失败：requirement_summary 不能为空。"
        current = await _current(ctx)
        state = _state()
        target: tuple[dict, PullRequest] | None = None
        if pr_number is not None and (pr_number <= 0 or relation != "same"):
            return "续接指定 PR 时，请传入正整数编号并使用 relation=\"same\"。"
        try:
            if current is not None and relation in {"same", "new"}:
                task = current[0]
                if task.pull_request_id is not None and ctx.pulls is not None:
                    number = await _linked_pull_number(ctx, task.pull_request_id)
                    if number is None:
                        raise PrLookupError("无法确认当前任务绑定的 PR，请核对任务。")
                    if pr_number is not None and pr_number != number:
                        return f"当前任务绑定的是 PR #{number}；请先确认要处理的任务。"
                    target = await ctx.pulls.lookup(number)
                    if target[1].state in {"merged", "closed"}:
                        current = await _current(ctx)
                        target = None
                        if relation == "same":
                            return f"PR #{number} 已合并或关闭，无法继续修改这份 PR。"
                elif task.pull_request_id is not None and relation == "same":
                    return "当前工作区无法核对任务绑定的 PR。"
                elif pr_number is not None:
                    return "当前已有进行中的任务，请先核对它与指定 PR 的关系。"
            if current is None and relation == "same":
                if pr_number is None:
                    return '当前没有可续接的活跃任务。请指定 PR 编号，或用 relation="new" 开始新任务。'
                if ctx.pulls is None:
                    return "当前工作区无法查询指定 PR。"
                target = await ctx.pulls.lookup(pr_number)
                if target[1].state != "open":
                    return f"PR #{pr_number} 已合并或关闭，无法继续修改这份 PR。"
            branches = _pull_branches(target[0]) if target is not None and relation == "same" else None
        except PrLookupError as exc:
            return str(exc)

        if current is not None:
            payload = _task_payload(current)
            if relation == "same":
                if target is not None and branches is not None:
                    branch, destination = branches
                    if (payload["branch"], payload["base_ref"]) != branches:
                        async with ctx.database.session() as db:
                            task = await dao.update_work_task(
                                db, scope=ctx.scope, task_id=int(payload["task_id"]),
                                branch=branch, base_ref=destination,
                            )
                            if task is not None:
                                payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id))
                    return await _bind(ctx, state, payload, target)
                current_branch = str(payload.get("branch") or "").strip()
                current_base = str(payload.get("base_ref") or "").strip()
                proposed_base = base_ref.strip()
                submissions = payload.get("submissions")
                latest_base = ""
                if isinstance(submissions, list) and submissions:
                    latest = submissions[-1]
                    if isinstance(latest, dict):
                        latest_base = str(latest.get("base_ref") or "").strip()
                repair_base = (
                    latest_base
                    if (
                        current_branch
                        and (not current_base or current_base == current_branch)
                        and latest_base
                        and latest_base != current_branch
                    )
                    else ""
                )
                if (
                    repair_base
                    and proposed_base
                    and proposed_base != repair_base
                ):
                    return (
                        f"任务 #{payload['task_id']} 的 base_ref 与最新 submission 冲突："
                        f"调用方给 {proposed_base!r}，submission 是 {repair_base!r}。"
                    )
                if repair_base:
                    # ``same`` 不再静默保留把头分支当成 base 的坏记录。
                    # 最新 submission 来自实际 push，用它修复任务根记录。
                    async with ctx.database.session() as db:
                        task = await dao.update_work_task(
                            db,
                            scope=ctx.scope,
                            task_id=int(payload["task_id"]),
                            base_ref=repair_base,
                        )
                        if task is not None:
                            payload = dao.work_task_payload(
                                task, await dao.submissions_for(db, task.id)
                            )
                return await _bind(ctx, state, payload, None)
            if relation == "new":
                return (
                    f"当前任务 #{payload['task_id']} 尚未结束"
                    f"（状态 {payload['status']}，分支 {payload['branch'] or '-'}）。"
                    "当前工作区不能开始新的写代码任务；请先完成当前任务、创建并合并 PR。"
                    "问答或新任务方案仍可继续。"
                )
            return (
                f"当前已有任务 #{payload['task_id']}。先确认这次需求是继续当前任务，"
                "还是一个需要等当前任务合并后再开始的新任务。"
            )

        pull_request_id = None
        branch = ""
        resolved_base = base_ref.strip()
        resolved_title = title.strip()
        status = "active"
        if target is not None and branches is not None:
            pull_request_id = target[1].id
            branch, resolved_base = branches
            resolved_title = resolved_title or target[1].title
            status = "pr_open"

        async with ctx.database.session() as db:
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            else:
                await dao.lock_repo(
                    db,
                    user_id=ctx.scope.user_id,
                    platform=ctx.scope.git_platform,
                    owner=ctx.scope.owner,
                    name=ctx.scope.repo,
                )
            existing = await dao.active_work_task(db, scope=ctx.scope)
            if existing is not None:
                return (
                    f"当前仓库已有进行中的任务 #{existing[0].id}。"
                    "请重新确认这次需求与该任务的关系。"
                )
            task = await dao.create_work_task(
                db,
                scope=ctx.scope,
                title=resolved_title or requirement[:80],
                requirement_summary=requirement,
                base_ref=resolved_base,
                branch=branch,
                pull_request_id=pull_request_id,
                status=status,
            )
            submissions = await dao.submissions_for(db, task.id)
            payload = dao.work_task_payload(task, submissions)
        return await _bind(ctx, state, payload, target)

    @tool
    async def recordTaskSubmission(
        task_id: int,
        commit_sha: str,
        head_sha: str,
        branch: str,
        base_ref: str,
        summary: str,
        merged_summary: str,
        changed_files: list[str] | None = None,
        verification: list[str] | None = None,
    ) -> str:
        """Persist coder's commit/push result and update the cumulative task summary."""
        values = {
            "commit_sha": commit_sha.strip(),
            "head_sha": head_sha.strip(),
            "branch": branch.strip(),
            "summary": summary.strip(),
            "merged_summary": merged_summary.strip(),
        }
        missing = [key for key, value in values.items() if not value]
        if missing:
            return "提交记录未保存：缺少 " + "、".join(missing)
        if values["commit_sha"] != values["head_sha"]:
            return (
                "提交记录未保存：commit_sha 与已推送 head_sha 不一致。"
                "请先确认 push 成功后再记录。"
            )
        state = _state()
        turn = state.delivery if state is not None else None
        facts = None
        try:
            if ctx.delivery is not None:
                if turn is None:
                    return "提交记录未保存：缺少本轮交付上下文。"
                facts = await inspect_candidate(ctx.delivery, base_ref.strip(), values["commit_sha"])
            async with ctx.database.session() as db:
                if ctx.delivery is not None:
                    await lock_delivery_scope(db, ctx.scope)
                result = await dao.append_task_submission(
                    db,
                    scope=ctx.scope,
                    task_id=task_id,
                    commit_sha=values["commit_sha"],
                    head_sha=values["head_sha"],
                    branch=values["branch"],
                    base_ref=base_ref.strip(),
                    summary=values["summary"],
                    merged_summary=values["merged_summary"],
                    changed_files=changed_files or [],
                    verification=verification or [],
                )
                if result is None:
                    return f"提交记录未保存：当前仓库没有任务 #{task_id}。"
                task, submission = result
                payload = dao.work_task_payload(
                    task, await dao.submissions_for(db, task.id)
                )
                candidate = (
                    await prepare_delivery(db, submission, facts, turn)
                    if facts is not None and turn is not None
                    else None
                )
        except (ValueError, DeliveryError) as exc:
            return f"提交记录未保存：{exc}"
        if turn is not None and candidate is not None:
            turn.candidate = candidate
            turn.submitted_id = candidate.submission_id
            payload["delivery"] = {
                "review_required": candidate.needs_review,
                "review_target": candidate.review_target() if candidate.needs_review else None,
                "review_id": candidate.review_id,
                "review_waiver": candidate.waiver,
                "change_kind": candidate.git.kind,
                "pr_authorization": authorization_source(
                    turn, candidate.git.kind, candidate.task_id,
                    candidate.submission_id, candidate.commit_sha,
                ),
            }
        if state is not None:
            state.work_task_id = task.id
            state.work_task_payload = payload
        return _json(payload)

    @tool
    async def updateWorkTask(
        task_id: int,
        current_summary: str | None = None,
        title: str | None = None,
        status: str | None = None,
    ) -> str:
        """Update the main-owned task summary, title, or lifecycle status."""
        allowed = {"active", "pr_open", "merged", "closed", "cancelled"}
        if status is not None and status not in allowed:
            return "任务未更新：status 只能是 active / pr_open / merged / closed / cancelled。"
        async with ctx.database.session() as db:
            task = await dao.update_work_task(
                db,
                scope=ctx.scope,
                task_id=task_id,
                current_summary=current_summary,
                title=title,
                status=status,
            )
            if task is None:
                return f"任务未更新：当前仓库没有任务 #{task_id}。"
            payload = dao.work_task_payload(
                task, await dao.submissions_for(db, task.id)
            )
        state = _state()
        if state is not None:
            state.work_task_id = task.id
            state.work_task_payload = payload
        return _json(payload)

    return [getActiveWorkTask, openWorkTask, recordTaskSubmission, updateWorkTask]


__all__ = ["WorkTaskContext", "build_work_task_tools"]
