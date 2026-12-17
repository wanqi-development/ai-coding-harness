"""Validate UI decisions and serialize the minimal LangGraph response."""

import logging
from typing import Protocol

from ai_coding_harness.core.interrupts import (
    CredentialStorageUnavailable,
    InterruptConflict,
    InterruptKind,
    InterruptNotFound,
)
from ai_coding_harness.db.dao.command_environment import EnvironmentKeyUnavailable
from ai_coding_harness.db.dao.work_tasks import active_credential_task
from ai_coding_harness.db.models import TurnInterrupt
from ai_coding_harness.server.interrupts.schema import (
    InterruptChoice,
    InterruptDecision,
    InterruptSubmission,
    SkillPublishResponse,
    SubmissionContext,
)

logger = logging.getLogger(__name__)

PLAN_DELETE_ACTION = "deletePlan"


class InterruptHandler(Protocol):
    async def prepare(
        self,
        row: TurnInterrupt,
        submission: InterruptSubmission,
        context: SubmissionContext,
    ) -> InterruptDecision: ...


def skill_roles(choice: str | None) -> list[str] | None:
    if not choice or not choice.startswith("allow:"):
        return None
    roles = choice.removeprefix("allow:").split(",")
    if len(roles) > 5:
        return None
    try:
        return sorted(set(SkillPublishResponse(roles=roles).roles))
    except ValueError:
        return None


def git_options(options: list[dict]) -> list[dict]:
    return [option for option in options if option.get("id") in {"allow", "deny"}]


class OptionHandler:
    async def prepare(
        self,
        row: TurnInterrupt,
        submission: InterruptSubmission,
        context: SubmissionContext,
    ) -> InterruptDecision:
        if not isinstance(submission, InterruptChoice):
            raise ValueError("当前中断需要提交审批选项")  # noqa: TRY004 - invalid submission

        options = row.payload["options"]

        if row.kind == InterruptKind.GIT_APPROVAL:
            options = git_options(options)

        choice = submission.choice

        if choice not in {item["id"] for item in options}:
            raise ValueError("无效中断选项")

        return InterruptDecision(
            decision=choice,
            response={"decision": choice},
        )


class SkillPublishHandler:
    async def prepare(
        self,
        row: TurnInterrupt,
        submission: InterruptSubmission,
        context: SubmissionContext,
    ) -> InterruptDecision:
        if not isinstance(submission, InterruptChoice):
            raise ValueError("Skill 发布需要提交审批选项")  # noqa: TRY004 - invalid submission

        choice = submission.choice

        options = {item["id"] for item in row.payload["options"]}
        if choice == "deny" and choice in options:
            return InterruptDecision(
                decision="deny",
                response={"decision": "deny"},
            )

        roles = skill_roles(choice)

        offered = row.payload["details"].get("roles")
        if (
            not roles
            or "allow" not in options
            or (offered is not None and not set(roles) <= set(offered))
        ):
            raise ValueError("请选择有效的 Skill 发布角色")

        decision = "allow:" + ",".join(roles)

        return InterruptDecision(
            decision=decision,
            response={
                "decision": decision,
                "roles": roles,
            },
        )


class CommandEnvironmentHandler:
    async def prepare(
        self,
        row: TurnInterrupt,
        submission: InterruptSubmission,
        context: SubmissionContext,
    ) -> InterruptDecision:
        details = row.payload["details"]
        if context.user_id is None or details.get("_user_id") != context.user_id:
            raise InterruptNotFound("凭证申请不存在")
        if isinstance(submission, InterruptChoice):
            if submission.choice != "deny":
                raise ValueError("无效的凭证处理选项")
            return InterruptDecision(decision="deny", response={"decision": "deny"})

        if not credential_submission_matches(details, set(submission.values)):
            raise ValueError("请填写本次申请的必填变量")

        async def save_credentials() -> None:
            if submission.mode == "task":
                task_id = details.get("_task_id")
                repository_id = details.get("_repository_id")
                if (
                    type(task_id) is not int
                    or type(repository_id) is not int
                    or not await active_credential_task(
                        context.db,
                        user_id=context.user_id,
                        session_id=row.session_id,
                        repository_id=repository_id,
                        task_id=task_id,
                    )
                ):
                    raise InterruptConflict("当前没有可以保存任务级凭证的有效任务。")

            if context.credentials is None:
                raise CredentialStorageUnavailable("临时凭证存储暂不可用。")
            try:
                await context.credentials.submit(
                    row.id,
                    mode=submission.mode,
                    values={
                        name: value.get_secret_value() for name, value in submission.values.items()
                    },
                )
            except EnvironmentKeyUnavailable:
                raise CredentialStorageUnavailable(
                    "环境变量加密密钥未配置或无效，请联系管理员。"
                ) from None
            except Exception:  # noqa: BLE001 - redact storage errors
                # Storage exception messages may contain the submitted value.
                logger.warning(
                    "临时凭证保存失败 session_id=%s interrupt_id=%s", row.session_id, row.id
                )
                raise CredentialStorageUnavailable("暂时无法保存凭证，请重试。") from None

        return InterruptDecision(
            on_accepted=save_credentials,
            decision=f"provide:{row.id}",
            response={
                "decision": "provide",
                "credential_ref": row.id,
            },
        )


HANDLERS: dict[InterruptKind, InterruptHandler] = {
    InterruptKind.GIT_APPROVAL: OptionHandler(),
    InterruptKind.PLAN_CLOSE: OptionHandler(),
    InterruptKind.SKILL_PUBLISH: SkillPublishHandler(),
    InterruptKind.COMMAND_ENVIRONMENT: CommandEnvironmentHandler(),
}


def credential_submission_matches(details: dict, names: set[str]) -> bool:
    requested = set(details["missing_env"])
    hints = details.get("env_hints", {})
    required = {name for name in requested if hints.get(name, {}).get("optional") is not True}
    return required <= names <= requested
