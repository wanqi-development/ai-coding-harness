"""按智能体的边界：不给它不该用的工具，拦下越界的调用。

两层看的是同一份策略（``safety/policy.py``），缺一层都能绕过去：

- ``awrap_model_call`` 把该角色不该用的工具从 ``request.tools`` 里摘掉 —— 模型**看不见**
  就不会选。与 ``profiles.py`` 开头那段是同一个取舍：撤掉选项比提示词劝阻有效。
- ``awrap_tool_call`` 在真要执行时再判一次。前一层管不住三件事：历史里带回来的调用、
  模型凭记忆硬写的调用名、以及 ``execute`` 里那条命令**往哪儿写**（工具名没错、参数越界）。
  这三种都只有在执行前拦。

拦下来返回一条 ``status="error"`` 的 ``ToolMessage``（与 ``middleware/tool_integrity.py``
同一条理由）：模型看得到理由、能换一种做法，图也不会因为一个被拒的调用塌掉。这条消息在
我们这一层就返回了，不再经过内侧的 ``RedactionMiddleware`` —— 理由里只有路径与规则名，
没有凭据值，本来也不需要脱敏。

只实现异步版：服务端统一走 ``astream_events``。子智能体不继承主智能体的中间件，
三个角色各自要挂一份（见 ``subagents.py``）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.types import Command, interrupt

from ai_coding_harness.agent.coder_target import coder_target_changed
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.middleware.repository_access import (
    PLATFORM_PR_TOOLS,
    TaskRead,
    resolve_resource,
    snapshot_directory,
)
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.constants.paths import draft_root, import_root
from ai_coding_harness.core.tool_errors import BindingError, is_tool_error, tool_error
from ai_coding_harness.safety.git_approval import (
    GitApprovalContext,
    create_git_approval,
    workspace_fingerprint,
)
from ai_coding_harness.safety.git_policy import (
    GitPolicyDecision,
    configured_protected_branches,
    evaluate_git_command,
    git_actions,
)
from ai_coding_harness.safety.permissions import CommandSafety
from ai_coding_harness.safety.policy import AgentPolicy, policy_for
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.sandbox.proxy import CommandOutcomeUnknown
from ai_coding_harness.server.git_receipts import reconcile_git
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.task_git import TaskGit, WorkspaceMismatch
from ai_coding_harness.session.workspace import workspace_directory, workspace_task
from ai_coding_harness.tools.context import get_configurable


def _tool_name(tool: Any) -> str:
    """工具名。``request.tools`` 里 ``BaseTool`` 与裸 dict 两种形态都可能出现。"""
    if isinstance(tool, Mapping):
        return str(tool.get("name") or "")
    return str(getattr(tool, "name", "") or "")


class BoundaryMiddleware(AgentMiddleware, MiddlewareProvider):
    """把某个智能体的活动范围落到实处。

    ``safety`` 只对 ``execute`` 生效（其它工具没有命令文本）：全局底线在
    ``OpenSandboxBackend.aexecute`` 也有一份，那里是最后一道，这里是能给出**可读理由**的
    那道 —— 在中间件拒绝，模型收到的是一条能照着改的错误消息，而不是一段看起来像命令
    输出的文字（后端把拒绝理由塞在 ``ExecuteResponse.output`` 里）。
    """

    @classmethod
    def build(cls, context: MiddlewareContext) -> BoundaryMiddleware:
        session, runtime = context.session, context.runtime
        task = workspace_task(runtime)
        policy = policy_for(
            "planning" if context.planning_policy else context.model_role,
            context.settings,
            skill_draft_root=draft_root(session.public_id) if context.is_skill_creator else None,
            skill_import_root=import_root(session.public_id) if context.is_skill_creator else None,
            project_root_override=task.repo_dir if task else None,
        )
        if context.is_skill_creator:
            return cls(policy)
        if not (context.is_main and context.profile.can_deliver):
            policy = replace(policy, hidden_tools=policy.hidden_tools | {"create_pr", "updateWorkTask", "closeWorkTask", "recoverTaskBranch"})
        approval = GitApprovalContext(
            database=context.services.database,
            session_id=session.db_id,
            repo_dir=policy.execution_cwd or workspace_directory(context.settings, session, runtime),
            backend=runtime.backend,
        )
        return cls(
            policy, context.services.safety, approval,
            settings=context.settings,
            policy_role="planning" if context.planning_policy else context.model_role,
            database=context.services.database,
            is_main=context.is_main,
            can_deliver=context.profile.can_deliver,
            is_skill_creator=context.is_skill_creator,
        )

    def __init__(
        self,
        policy: AgentPolicy,
        safety: CommandSafety | None = None,
        approval: GitApprovalContext | None = None,
        *,
        settings: Any = None,
        policy_role: str | None = None,
        database: Any = None,
        is_main: bool = False,
        can_deliver: bool = False,
        is_skill_creator: bool = False,
    ) -> None:
        self._policy = policy
        self._safety = safety
        self._approval = approval
        self._settings = settings
        self._policy_role = policy_role or policy.name
        self._database = database or (approval.database if approval is not None else None)
        self._is_main = is_main
        self._can_deliver = can_deliver
        self._is_skill_creator = is_skill_creator

    def _resolve_turn(self, turn: Any) -> tuple[AgentPolicy, GitApprovalContext | None]:
        """Build this call's boundary from its current TurnContext snapshot."""
        if turn is None or self._settings is None or self._is_skill_creator:
            return self._policy, self._approval
        session, runtime = turn.session, turn.runtime
        task = workspace_task(runtime)
        policy = policy_for(
            self._policy_role,
            self._settings,
            project_root_override=task.repo_dir if task else None,
        )
        if not (self._is_main and self._can_deliver):
            policy = replace(policy, hidden_tools=policy.hidden_tools | {"create_pr", "updateWorkTask", "closeWorkTask", "recoverTaskBranch"})
        if task and task.task_id is None:
            policy = replace(policy, writes_project=False, write_roots=())
        approval = None
        if self._database is not None and runtime.backend is not None:
            approval = GitApprovalContext(
                database=self._database,
                session_id=session.db_id,
                repo_dir=policy.execution_cwd or workspace_directory(self._settings, session, runtime),
                backend=runtime.backend,
            )
        return policy, approval

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        hidden = self._policy.hidden_tools
        if self._settings is not None and not self._is_skill_creator:
            hidden = policy_for(self._policy_role, self._settings).hidden_tools
        if hidden:
            kept = [tool for tool in request.tools if _tool_name(tool) not in hidden]
            if len(kept) != len(request.tools):
                request = request.override(tools=kept)
        response = await handler(request)
        model = response.model_response if isinstance(response, ExtendedModelResponse) else response
        if isinstance(model, ModelResponse) and model.result and isinstance(model.result[-1], AIMessage):
            calls = model.result[-1].tool_calls
            if len(calls) > 1 and any(call["name"] == "openWorkTask" for call in calls):
                # Resolve every call before LangChain creates parallel ToolNode sends.
                model.result.extend(
                    ToolMessage(
                        name=call["name"], tool_call_id=call["id"] or "", status="error",
                        content=tool_error("INVALID_TOOL_BATCH", "绑定操作不能与其他工具并行，本批工具均未执行。"),
                    ) for call in calls
                )
        return response

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        call = request.tool_call
        name = str(call.get("name") or "")
        args = call.get("args")
        args = args if isinstance(args, Mapping) else {}
        messages = (request.state or {}).get("messages") or ()
        batch = next((message.tool_calls for message in reversed(messages)
                      if isinstance(message, AIMessage)
                      and any(item.get("id") == call.get("id") for item in message.tool_calls)), ())
        bindings = [item for item in batch if item["name"] == "openWorkTask"]
        if any(item["name"] in {"closeWorkTask", "recoverTaskBranch"} for item in batch) and len(batch) != 1:
            return self._tool_error(request, tool_error("INVALID_TOOL_BATCH", "关闭任务或切回分支不能与其他工具并行。"))
        turn = getattr(request.runtime, "context", None)
        if not isinstance(turn, TurnContext):
            turn = current_turn()
        if coder_target_changed(turn):
            return self._tool_error(request, tool_error("TARGET_MISMATCH", "Coder 委派目标或沙箱版本已变化。"))
        if bindings and len(batch) != 1:
            return self._tool_error(request, tool_error("INVALID_TOOL_BATCH", "打开任务不能与其他工具并行。"))
        if isinstance(turn, TurnContext) and self._settings and not self._is_skill_creator:
            shared = name in {"ls", "glob", "grep", "read_file", "prepare_local_review", "save_review"}
            lock_task = not self._is_main and (shared or name in {"write_file", "edit_file", "execute"})
            async with AsyncExitStack() as stack:
                try:
                    key = await resolve_resource(
                        turn, self._settings, self._policy_role, name, args, check_under_lock=lock_task,
                    )
                    if isinstance(key, TaskRead):
                        if self._safety and name == "execute" and self._safety.check(args["command"]):
                            raise BindingError("POLICY_DENIED", "只读查询未通过命令安全检查。")
                        content = await turn.binding_service.inspect_task(turn, key)
                        return ToolMessage(content=redact(content, turn.redact_terms(self._settings)), name=name,
                                           tool_call_id=call["id"])
                    if key:
                        if key[0] and lock_task:
                            await stack.enter_async_context(turn.binding_service.execution(turn, key, shared=shared))
                        else:
                            stack.enter_context(turn.use_resource(key))
                except BindingError as exc:
                    return self._tool_error(request, tool_error(exc.code, str(exc), **exc.details))
                except ValueError as exc:
                    return self._tool_error(request, tool_error("WORKSPACE_UNAVAILABLE", redact(str(exc), turn.redact_terms(self._settings))))
                except (OSError, TimeoutError, RuntimeError):
                    return self._tool_error(request, tool_error("WORKSPACE_UNAVAILABLE", "目标仓库暂时不可用。"))
                if key:
                    try:
                        workspace = turn.workspace
                        result = await self._checked(request, handler, turn, name, args)
                        if workspace and workspace.base_version and name in {"ls", "read_file", "glob", "grep", "execute"}:
                            try:
                                await workspace.check_base(turn.session.repo.web_url)
                            except (ValueError, OSError, TimeoutError, RuntimeError):
                                return self._tool_error(request, tool_error(
                                    "WORKSPACE_UNAVAILABLE", "读取期间无法核验基础工作区版本，已丢弃本次结果。",
                                ), result=result)
                        if (workspace and workspace.source and name in {"execute", "ls", "glob", "grep", "read_file"}
                                and isinstance(result, ToolMessage) and result.status != "error"
                                and isinstance(result.content, str) and turn.workspace is workspace):
                            reviewed = workspace.task.reviewed_sha
                            if reviewed:
                                prefix = f"原审查提交 {reviewed}，按当前代码逐项核实。"
                                if workspace.source.blocked:
                                    prefix += "当前同步受阻，不能确认新版修复结果。"
                                return result.model_copy(update={
                                    "content": prefix + workspace.source.message + "\n" + result.text,
                                })
                            if workspace.source.blocked or workspace.source.relation == "advanced":
                                return result.model_copy(update={"content": workspace.source.message + "\n" + result.text})
                        return result
                    except GraphInterrupt as exc:
                        self._remember_approvals(turn, exc)
                        raise
                    except (TimeoutError, CommandOutcomeUnknown):
                        if name not in {"execute", "write_file", "edit_file"}:
                            raise
                        return self._tool_error(request, tool_error(
                            "COMMAND_OUTCOME_UNKNOWN", "操作结果未知，请先核验工作区，禁止自动重试。",
                        ))
        try:
            return await self._checked(request, handler, turn, name, args)
        except GraphInterrupt as exc:
            if name == "execute" and isinstance(turn, TurnContext):
                self._remember_approvals(turn, exc)
            raise

    @staticmethod
    def _remember_approvals(turn: TurnContext, exc: GraphInterrupt) -> None:
        task = turn.task
        if task is None:
            return
        for item in exc.args[0]:
            if isinstance(item.value, Mapping):
                approval_id = item.value.get("approval_id")
                if isinstance(approval_id, str) and approval_id:
                    turn.approval_tasks[approval_id] = task

    async def _checked(self, request, handler, turn, name, args):
        call = request.tool_call
        policy, approval = self._resolve_turn(None if name in PLATFORM_PR_TOOLS else turn)
        if isinstance(turn, TurnContext) and turn.task_closed and name in {"execute", "write_file", "edit_file", "create_pr", "task"}:
            return self._tool_error(request, tool_error("TASK_CLOSED", "本轮任务已关闭。"))
        if policy.name == "coder" and name in {"write_file", "edit_file", "execute"} and (
            isinstance(turn, TurnContext) and not (turn.task and turn.task.task_id)
        ):
            return self._tool_error(request, tool_error("TASK_REQUIRED", "仓库修改需要已打开的任务。"))
        reason = policy.check_tool(name, args)
        if name in {"write_file", "edit_file"} and ".git" in str(args.get("file_path", "")).split("/"):
            reason = "不允许直接修改 Git 元数据"
        if name == "execute" and any(str(k).startswith("GIT_") for k in args.get("required_env") or ()):
            reason = "禁止覆盖 Git 环境"
        bound = name not in PLATFORM_PR_TOOLS and isinstance(turn, TurnContext) and turn.task and turn.task.task_id
        source = turn.workspace.source if bound else None
        if source and source.blocked and (args.get("required_env") or not source.permits(
            name, args.get("command"), coder=policy.name == "coder",
        )):
            return self._tool_error(request, tool_error("PR_SYNC_BLOCKED", source.message))
        if bound and name in {"execute", "write_file", "edit_file", "create_pr"}:
            original_handler = handler

            async def guarded(req):
                return await self._guarded(req, original_handler, turn, name, args)

            handler = guarded
        if reason is None:
            command = args.get("command") if name == "execute" else None
            if isinstance(command, str):
                if self._safety is not None:
                    reason = self._safety.check(command)
                if reason is None:
                    root = approval.repo_dir if approval is not None else policy.project_root
                    if policy.name == "reviewer" and isinstance(turn, TurnContext) and turn.resource_key:
                        # Only the routed, pinned snapshot may serve as a read-only Git root.
                        directory = snapshot_directory(command)
                        if directory and any(t.snapshot_dir == directory for t in turn.pr.review_targets.values()):
                            root = directory
                    git = evaluate_git_command(
                        command,
                        repo_root=root,
                        task_branch=turn.task.branch if isinstance(turn, TurnContext) and turn.task else None,
                        protected_branches=configured_protected_branches(),
                        workspace_inspection=policy.name in {"qa", "orchestrate", "reviewer"},
                    )
                    if git.level != "deny" and source and source.relation == "diverged" and command == f"git merge {source.remote}":
                        git = GitPolicyDecision("approval", "merge", source.message, "pr_source_merge", (source.remote,))
                    if git.level == "deny":
                        reason = git.reason
                    elif policy.name == "coder" and isinstance(turn, TurnContext) and turn.task and turn.task.task_id:
                        actions = git_actions(command)
                        if actions & {"commit", "push", "merge", "cherry-pick", "reset", "revert", "ls-remote", "fetch"}:
                            original = handler

                            async def tracked(req):
                                return await self._tracked_git(req, original, turn, actions)

                            handler = tracked
                    if reason is None and bound and (git.level == "approval" or git_actions(command) & {"commit", "push"}):
                        try:
                            guard = TaskGit.bound(turn.session, turn.workspace)
                            await guard.check(turn.workspace.sandbox, git_actions(command), lease=git.risk == "force_push")
                        except WorkspaceMismatch as exc:
                            return self._tool_error(request, str(exc))
                        except (RuntimeError, OSError, ValueError):
                            return self._tool_error(request, "无法核验 Git 操作目标。")
                    if reason is None and git.level == "approval":
                        return await self._approval_result(
                            request,
                            handler,
                            approval=approval,
                            command=command,
                            decision=git,
                        )
            if reason is None:
                result = await handler(request)
                if isinstance(result, ToolMessage) and is_tool_error(result.content):
                    return result.model_copy(update={"status": "error"})
                return result
        return ToolMessage(
            content=tool_error("POLICY_DENIED", f"{reason}。本轮未执行。"),
            name=name or "unknown",
            tool_call_id=call.get("id") or "",
            status="error",
        )

    async def _guarded(self, request, handler, turn, name, args):
        command = args.get("command", "") if name == "execute" else ""
        actions = git_actions(command)
        if name == "create_pr":
            actions.add("push")
        try:
            guard = TaskGit.bound(turn.session, turn.workspace)
            await guard.check(turn.workspace.sandbox, actions, lease="--force-with-lease" in command)
            if turn.task.pull_request_id and actions & {"push", "merge", "fetch", "ls-remote"} and name == "execute":
                if not turn.binding_service:
                    raise ValueError("缺少任务来源核验服务。")
                source = await turn.binding_service.check_remote(turn)
                if ("push" in actions and source.relation not in {"equal", "ahead"}) or not source.permits(
                    name, command, coder=self._policy_role == "coder",
                ):
                    return self._tool_error(request, tool_error("PR_SYNC_BLOCKED", source.message))

        except WorkspaceMismatch as exc:
            return self._tool_error(request, str(exc))
        except (RuntimeError, OSError, ValueError):
            return self._tool_error(request, "任务工作区或 PR 来源已变化或无法核验，原操作与审批失效，未执行操作。")
        result = await handler(request)
        if name == "execute":
            try:
                await guard.check(turn.workspace.sandbox)
            except WorkspaceMismatch as exc:
                return self._tool_error(request, f"命令已调用，{exc}", result=result)
            except (RuntimeError, OSError, ValueError):
                return self._tool_error(request, "命令已调用，无法复核任务工作区，请先核实现场。", result=result)
        return result

    async def _tracked_git(self, request, handler, turn, actions):
        # Ordinary execution and consumed approvals enter here. Interrupts propagate unchanged.
        remote = bool(actions & {"push", "ls-remote"})
        try:
            before = await reconcile_git(self._database, turn, remote=remote)
        except Exception:  # noqa: BLE001 - avoid exposing sandbox or DB credentials
            return self._tool_error(request, "任务工作区或 Git 回执无法核验，命令未执行。")
        result = await handler(request)
        try:
            after = await reconcile_git(self._database, turn, remote=remote)
        except Exception:  # noqa: BLE001 - preserve the original result on receipt failure
            after = None
            note = "命令已调用，Git 回执待补记，操作结果尚未核实。"
        else:
            note = f"任务提交 {after['latest_commit_sha'] or '无'}"
            if remote:
                note += f"，远端分支 HEAD {after['latest_head_sha'] or '不存在'}"
            elif before["latest_commit_sha"] == after["latest_commit_sha"]:
                note += "（未变化）"
        if turn.task.pull_request_id and turn.binding_service and actions & {"push", "merge", "commit"}:
            try:
                state = await turn.binding_service.check_remote(turn, observe=after is not None)
                note += "。" + state.message
            except (ValueError, OSError, RuntimeError, TimeoutError):
                note += "。PR 来源复核失败，请重新核验，禁止自动重试或强推。"
            if isinstance(result, ToolMessage) and (result.status == "error" or is_tool_error(result.content)):
                return self._tool_error(request, tool_error("PR_COMMAND_FAILED", note, result=result.text), result=result)
        if isinstance(result, ToolMessage) and result.status != "error" and not is_tool_error(result.content):
            return result.model_copy(update={"content": result.text + "\n" + note})
        return result

    async def _approval_result(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
        *,
        approval: GitApprovalContext | None,
        command: str,
        decision,
    ) -> ToolMessage | Command[Any]:
        if approval is None:
            return self._tool_error(
                request,
                "该命令需要人工审批，但当前运行没有审批上下文",
            )
        thread_id = str(get_configurable("thread_id") or "")
        call_id = str(request.tool_call.get("id") or "")
        try:
            row = await create_git_approval(
                approval,
                command=command,
                tool_call_id=call_id,
                thread_id=thread_id,
                decision=decision,
            )
        except Exception:  # noqa: BLE001 - snapshot failure must fail closed
            return self._tool_error(
                request,
                "需要审批，但无法创建恢复快照，命令未执行。",
            )
        response = interrupt(interrupts.graph_payload(row))
        if not isinstance(response, dict) or response.get("approval_id") != row.id:
            return self._tool_error(request, "审批与当前 Git 命令不匹配，命令未执行。")
        recorded_choice = interrupts.decision_for(row)
        choice = recorded_choice if response.get("choice") == recorded_choice else None
        if choice != "allow":
            return self._tool_error(
                request,
                f"{decision.reason}。用户拒绝执行。",
            )
        try:
            fingerprint = await workspace_fingerprint(approval, decision.risk)
        except Exception:  # noqa: BLE001 - fingerprint failure must fail closed
            return self._tool_error(request, "无法复核 Git 工作区，命令未执行。")
        if fingerprint != interrupts.details_for(row).get("fingerprint"):
            return self._tool_error(request, "Git 工作区已变化，命令未执行。")
        async with approval.database.session() as db:
            consumed = await interrupts.consume_git_approval(
                db, session_id=approval.session_id, approval_id=row.id, thread_id=thread_id,
                tool_call_id=call_id, command=command, risk=decision.risk, fingerprint=fingerprint,
            )
        if not consumed:
            return self._tool_error(
                request,
                "审批已失效或与当前 Git 命令不匹配，命令没有执行。",
            )
        return await handler(request)

    @staticmethod
    def _tool_error(
        request: ToolCallRequest, text: str, *, result: ToolMessage | Command[Any] | None = None,
    ) -> ToolMessage:
        call = request.tool_call
        return ToolMessage(
            content=text if is_tool_error(text) else tool_error("GIT_OPERATION_BLOCKED", text),
            artifact=result.artifact if call.get("name") == "execute" and isinstance(result, ToolMessage) else None,
            name=str(call.get("name") or "unknown"),
            tool_call_id=call.get("id") or "",
            status="error",
        )
