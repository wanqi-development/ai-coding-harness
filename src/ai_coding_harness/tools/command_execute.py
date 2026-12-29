"""Sandbox execute tool with per-command opt-in to configured variables."""

import logging
from typing import Annotated

from cryptography.exceptions import InvalidTag
from deepagents.backends.protocol import ExecuteResponse, SandboxBackendProtocol
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, Field, StringConstraints

from ai_coding_harness.agent.turn_context import current_task
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.config import Settings
from ai_coding_harness.core.tool_errors import invalid_arguments, tool_error
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.command_environment import (
    EnvironmentKeyUnavailable,
    command_variables,
    environment_cipher,
)
from ai_coding_harness.db.dao.work_tasks import active_credential_task
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.command_credentials import (
    CredentialInputError,
    request_command_variables,
)
from ai_coding_harness.tools.context import get_redact_terms
from ai_coding_harness.tools.repository_args import RepositoryArgs

logger = logging.getLogger(__name__)


EnvironmentName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]


class EnvironmentHint(BaseModel):
    optional: bool = Field(default=False, description="缺少此变量时，用户是否可以留空并继续执行。仅命令可在缺少此变量时运行才设为 true。")
    description: str = Field(default="", max_length=240, description="说明命令如何使用该变量。")
    example: str = Field(default="", max_length=240, description="虚构的格式示例，严禁填写真实凭证。")


class ExecuteInput(RepositoryArgs):
    command: str = Field(description="在本次指定的仓库目录中运行的 Shell 命令。")
    timeout: int | None = Field(default=None, ge=0, le=3600, description="超时秒数，省略时使用沙箱默认值。")
    required_env: list[EnvironmentName] = Field(
        default_factory=list, max_length=32,
        description="仅填写当前命令确实需要的已配置环境变量名，不填写变量值。省略时不注入。",
    )
    env_hints: dict[EnvironmentName, EnvironmentHint] | None = Field(
        default=None, max_length=32,
        description="按 required_env 中的变量名提供 description（用途）、example（虚构格式示例）和 optional（是否允许跳过，默认必填）。",
    )


class InvalidateTaskEnvInput(RepositoryArgs):
    name: EnvironmentName = Field(description="要清除的任务级临时环境变量名，例如 API_TOKEN。")


def build_invalidate_task_env_tool(
    *, database: Database, session_id: int, user_id: int, session_repo_id: int | None,
    temporary_credentials: TemporaryCredentials,
) -> BaseTool:
    @tool("invalidateTaskEnv", args_schema=InvalidateTaskEnvInput)
    async def invalidate_task_env(name: str, session_repo_id: int | None = None) -> str:
        """按用户要求清除当前任务和当前仓库的单个临时变量。先完成清除，再执行依赖该变量的命令。"""
        task = current_task()
        task_id = task.task_id if task else None
        if type(task_id) is not int or task.session_id != session_id:
            return tool_error("TASK_REQUIRED", "当前轮次没有已绑定的任务，无法清除任务级临时变量。")
        async with database.session() as db:
            target = await command_variables(
                db, user_id=user_id, session_id=session_id, session_repo_id=task.session_repo_id, names=(),
            )
            if target is None:
                return tool_error("REPOSITORY_MISMATCH", "无法核验本轮命令的仓库工作区或会话权限。")
            repository_id, _ = target
            if not await active_credential_task(
                db, user_id=user_id, session_id=session_id, repository_id=repository_id, task_id=task_id,
            ):
                return tool_error("TASK_MISMATCH", "当前任务不属于此会话和仓库，或任务已结束。")

        key = temporary_credentials.task_key(user_id, session_id, repository_id, task_id)
        try:
            removed = await temporary_credentials.invalidate_task_variable(key, name)
        except Exception:  # noqa: BLE001 - storage failures must not expose credential data
            logger.warning("清除任务级临时变量失败 session_id=%s task_id=%s", session_id, task_id)
            return tool_error("CREDENTIALS_UNAVAILABLE", "暂时无法清除任务级临时变量。")
        if not removed:
            return f"当前任务没有可清除的任务级临时值：{name}。"
        return f"已清除当前任务的临时变量 {name}。后续命令将按原优先级重新解析。"

    invalidate_task_env.handle_validation_error = invalid_arguments
    return invalidate_task_env


def build_execute_tool(
    *,
    backend: SandboxBackendProtocol,
    sandbox_backend: OpenSandboxBackend,
    database: Database,
    settings: Settings,
    session_id: int,
    user_id: int,
    session_repo_id: int | None,
    cwd: str,
    temporary_credentials: TemporaryCredentials | None = None,
    qa_read_only: bool = False,
) -> BaseTool:
    default_binding = session_repo_id

    description = (
        "基础仓库可执行只读分析。任务查询使用 getWorkTask 返回的绝对路径，每次仅一条 "
        "git -C <worktree> status、diff 或 log，或以 ls、cat 读取单一路径，不注入环境变量。"
        if qa_read_only else "在本次指定的仓库目录中执行命令。基础副本只读，任务分支由系统管理，禁止自行切换、重建或 rebase。"
        "需要测试凭证时，通过 required_env 声明变量名。"
    )

    @tool("execute", args_schema=ExecuteInput, description=description)
    async def execute(
        command: str, runtime: ToolRuntime, timeout: int | None = None, required_env: list[str] | None = None,
        env_hints: dict[str, EnvironmentHint] | None = None, session_repo_id: int | None = None,
    ) -> ToolMessage:

        def error(message: str) -> ToolMessage:
            return ToolMessage(
                content=tool_error("COMMAND_BLOCKED", message), name="execute",
                tool_call_id=runtime.tool_call_id, status="error",
            )

        turn = getattr(runtime, "context", None)
        active_task = getattr(turn, "task", None) if turn is not None and not qa_read_only else None
        active_backend = getattr(getattr(turn, "runtime", None), "backend", None) or backend
        active_cwd = turn.task.repo_dir if getattr(turn, "resource_key", None) or active_task else cwd
        active_repo_id = active_task.session_repo_id if active_task is not None else default_binding
        if turn is not None and not qa_read_only and active_task is None:
            return error("当前轮次尚未绑定工作区，命令未执行。")
        if turn is not None and not qa_read_only:
            active_session = getattr(turn, "session", None)
            active_user_id = getattr(active_session, "user_id", None)
            if (active_session is None or active_session.db_id != session_id
                    or (active_user_id is not None and active_user_id != user_id)):
                return error("目标工作区会话身份与命令工具不一致，命令未执行。")
        elif qa_read_only:
            active_session = getattr(turn, "session", None)
            if active_session is not None and active_session.db_id != session_id:
                return error("当前只读工作区会话身份与命令工具不一致，命令未执行。")

        if not required_env:
            options = {"timeout": timeout} if timeout is not None else {}
            if qa_read_only:
                active_sandbox_backend = getattr(active_backend, "default", None) or sandbox_backend
                if not isinstance(active_sandbox_backend, OpenSandboxBackend):
                    return error("QA 当前会话只读工作区不可用，命令未执行。")
                result = await active_sandbox_backend.aexecute(command, cwd=active_cwd, **options)
            else:
                result = await active_backend.aexecute(command, **options)
            return _reply(result, runtime.tool_call_id)

        names = tuple(dict.fromkeys(required_env))
        async with database.session() as db:
            target = await command_variables(
                db, user_id=user_id, session_id=session_id,
                session_repo_id=active_repo_id if not qa_read_only else None, names=names,
            )
        if target is None:
            return error("无法核验本轮命令的仓库工作区或会话权限，命令未执行。")
        repository_id, stored = target
        optional_names = {name for name, hint in (env_hints or {}).items() if hint.optional}
        temporary = {}
        submission_key = None
        if temporary_credentials is not None:
            terms = get_redact_terms()
            hints = {
                name: {
                    **{field: redact(value.strip(), terms) for field, value in
                       (("description", hint.description), ("example", hint.example)) if value.strip()},
                    **({"optional": True} if hint.optional else {}),
                }
                for name, hint in (env_hints or {}).items() if name in names
            }
            try:
                temporary, submission_key = await request_command_variables(
                    database=database, settings=settings, store=temporary_credentials, runtime=runtime,
                    session_id=session_id, user_id=user_id, repository_id=repository_id,
                    names=names, configured_names=set(stored), env_hints=hints,
                )
            except CredentialInputError as exc:
                return error(str(exc))
        try:
            missing = [
                name for name in names if name not in optional_names and name not in stored and name not in temporary
            ]
            if missing:
                return error(f"缺少环境变量：{'、'.join(missing)}，命令未执行。")
            return await run_with_variables(
                command, timeout, runtime.tool_call_id, repository_id, stored, temporary,
                active_backend=active_backend, active_cwd=active_cwd,
            )
        finally:
            if submission_key is not None and temporary_credentials is not None:
                await temporary_credentials.discard(submission_key)

    async def run_with_variables(
        command, timeout, tool_call_id, repository_id, stored, temporary, *, active_backend, active_cwd,
    ) -> ToolMessage:
        try:
            cipher = environment_cipher(settings) if stored else None
            envs = {
                name: cipher.decrypt(value[:12], value[12:], scope.associated_data(name)).decode()
                for name, (scope, value) in stored.items() if cipher is not None and name not in temporary
            }
            envs.update(temporary)
        except (EnvironmentKeyUnavailable, InvalidTag, ValueError):
            logger.error("无法解密命令环境配置 session_id=%s repository_id=%s", session_id, repository_id)
            return ToolMessage(
                content=tool_error("CREDENTIALS_UNAVAILABLE", "无法解密命令环境变量。命令未执行。"),
                name="execute", tool_call_id=tool_call_id, status="error",
            )

        logger.info("使用命令环境配置 user_id=%s session_id=%s repository_id=%s variables=%s",
                    user_id, session_id, repository_id,
                    {name: "temporary" if name in temporary else
                     "session_repository" if stored[name][0].session_repository_id is not None else
                     "repository" if stored[name][0].repository_id is not None else "session" for name in envs})
        active_sandbox_backend = getattr(active_backend, "default", None) or sandbox_backend
        if not isinstance(active_sandbox_backend, OpenSandboxBackend):
            return ToolMessage(
                content=tool_error("CREDENTIALS_UNAVAILABLE", "目标工作区不支持安全的凭证注入，命令未执行。"),
                name="execute", tool_call_id=tool_call_id, status="error",
            )
        result = await active_sandbox_backend.aexecute(command, timeout=timeout, envs=envs, cwd=active_cwd)
        return _reply(result, tool_call_id)

    execute.handle_validation_error = invalid_arguments
    return execute


def _reply(result: ExecuteResponse, tool_call_id: str) -> ToolMessage:
    parts = [result.output]
    if result.exit_code is not None:
        status = "succeeded" if result.exit_code == 0 else "failed"
        parts.append(f"\n[Command {status} with exit code {result.exit_code}]")
    if result.truncated:
        parts.append("\n[Output was truncated due to size limits]")
    return ToolMessage(
        content="".join(parts), name="execute", tool_call_id=tool_call_id,
        artifact={"exit_code": result.exit_code},
    )
