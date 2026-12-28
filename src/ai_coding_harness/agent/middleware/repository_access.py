"""Resolve a repository for one tool call, without switching shared turn state."""

import re
from pathlib import PurePosixPath

from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.safety.git_policy import git_actions

FILES = {"ls", "read_file", "glob", "grep", "edit_file", "write_file"}
PLATFORM_PR_TOOLS = frozenset({"get_pr_info", "list_pr_comments", "comment_pr", "close_pr"})
BASE = {"sync_repo_code", "prepare_pr_review"}
STEPS = {"recordPlanStep", "update_step_definition"}
ROUTED = FILES | BASE | STEPS | {
    "execute", "getExecutionEnvironment", "create_pr", "save_review", "invalidateTaskEnv",
}


def snapshot_directory(command: str) -> str | None:
    paths = set(re.findall(r"/tmp/aih-pr-review-[0-9a-f]{32}", command))
    if len(paths) > 1:
        raise BindingError("REPOSITORY_MISMATCH", "一次调用只能读取一个审查快照。")
    return next(iter(paths), None)


async def resolve_resource(turn, settings, role, name, args):
    session, _ = turn.base_workspace
    service = turn.binding_service
    if not service or name not in ROUTED or not getattr(session, "repositories", None):
        return None
    root = PurePosixPath(settings.sandbox_project_dir)
    task_rows = {r["session_repo_id"]: r for r in turn.opened_task.get("repositories", ())}
    base = (role == "qa" or not turn.task_id or name in BASE
            or (name == "save_review" and args.get("stage") == "pr"))
    key = args.get("session_repo_id")
    if key is not None and (type(key) is not int or key <= 0):
        raise BindingError("INVALID_ARGUMENTS", "session_repo_id 必须为正整数。")
    if name in STEPS:
        if not turn.task_id:
            raise BindingError("TASK_REQUIRED", "实施步骤需要打开方案任务。")
        key = await service.step_repository(turn, args.get("plan_id"), args.get("step_id"))
    if args.get("task_id") is not None and args["task_id"] != turn.task_id:
        raise BindingError("TARGET_MISMATCH", "工具参数与本轮任务不一致。")
    command = args.get("command", "") if name == "execute" else ""
    command = command if isinstance(command, str) else ""
    actions = git_actions(command) if command else set()
    existing = bool(actions & {"commit", "push"}) or name == "create_pr"
    paths = []
    if name in FILES:
        path = str(args.get("file_path") or args.get("path") or "")
        if path.startswith("/") and not PurePosixPath(path).is_relative_to(root):
            if ".." in PurePosixPath(path).parts:
                raise BindingError("INVALID_PATH", "路径不能包含上级目录。")
            return None
        if path.startswith(("repos/", "tasks/")):
            raise BindingError("INVALID_PATH", "仓库目录需要使用完整的绝对路径。")
        paths.append(path)
    directory = snapshot_directory(command)
    if command:
        if directory:
            matches = [
                binding_id for binding_id, state in turn.repository_pr.items()
                for (rid, _), target in state.review_targets.items()
                if target.snapshot_dir == directory and session.get_repository(binding_id).repository_id == rid
            ]
            if len(matches) != 1 or key not in (None, matches[0]):
                raise BindingError("REPOSITORY_MISMATCH", "审查快照与仓库不一致。")
            key, base = matches[0], True
        paths.extend(re.findall(re.escape(str(root)) + r"""[^\s'";&|()]*""", command))
        if re.search(r"(?:^|[\s/])\.\.(?:/|\s|$)", command):
            raise BindingError("INVALID_PATH", "命令不能跨越仓库根目录。")
    roots = {root / b.checkout_subdir: (True, b.id) for b in session.repositories.values()}
    roots.update({PurePosixPath(r["worktree"]): (False, k) for k, r in task_rows.items()})
    selected = set()
    for raw in paths:
        path = PurePosixPath(raw)
        if ".." in path.parts:
            raise BindingError("INVALID_PATH", "路径不能包含上级目录。")
        if path.is_absolute():
            match = next((v for p, v in roots.items() if path.is_relative_to(p)), None)
            if not match:
                raise BindingError("REPOSITORY_MISMATCH", "路径不属于可访问的仓库目录。")
            selected.add(match)
    if selected:
        if len(selected) != 1:
            raise BindingError("REPOSITORY_MISMATCH", "一次调用涉及多个仓库目录。")
        if directory:
            raise BindingError("REPOSITORY_MISMATCH", "审查快照与工作区不能混用。")
        base, located = selected.pop()
        if (key is not None and key != located) or (role == "qa" and not base):
            raise BindingError("REPOSITORY_MISMATCH", "仓库编号、角色或路径不一致。")
        key = located
    if base and (existing or name in {"edit_file", "write_file", "invalidateTaskEnv"}):
        raise BindingError("TASK_REQUIRED", "该操作只允许使用任务工作区。")
    choices = session.repositories if base else task_rows
    if key is None:
        if len(choices) != 1:
            raise BindingError("REPOSITORY_REQUIRED", "无法唯一确定目标仓库。",
                               session_repo_ids=sorted(choices))
        key = next(iter(choices))
    if key not in choices:
        raise BindingError("REPOSITORY_MISMATCH", "指定仓库不属于授权范围。")
    return await service.prepare(turn, key, base=base, existing=existing)
