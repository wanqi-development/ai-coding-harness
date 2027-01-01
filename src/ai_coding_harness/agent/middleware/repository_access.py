"""Resolve a repository for one tool call, without switching shared turn state."""

import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath

from deepagents.middleware.filesystem import GlobSchema, GrepSchema, LsSchema, ReadFileSchema
from pydantic import ValidationError

from ai_coding_harness.agent.coder_target import coder_sources
from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.safety.git_policy import git_actions
from ai_coding_harness.safety.policy import qa_task_command

FILES = {"ls", "read_file", "glob", "grep", "edit_file", "write_file"}
PLATFORM_PR_TOOLS = frozenset({"get_pr_info", "list_pr_comments", "comment_pr", "close_pr"})
BASE = {"sync_repo_code", "prepare_pr_review"}
STEPS = {"recordPlanStep", "update_step_definition"}
ROUTED = FILES | BASE | STEPS | {
    "execute", "getExecutionEnvironment", "create_pr", "prepare_local_review", "save_review", "invalidateTaskEnv",
}


@dataclass(frozen=True)
class TaskRead:
    directory: PurePosixPath
    task_id: int
    binding_id: int
    operation: str
    relative: str
    options: dict
    git: list[str]


def qa_task_read(session, root, name, args):
    """Resolve a single canonical task path without using or publishing execution state."""
    prefix = root / "tasks"
    operation, git = name, []
    path = args.get("file_path" if name in {"read_file", "edit_file", "write_file"} else "path") or ""
    if name == "execute":
        command = args.get("command", "")
        if not isinstance(command, str):
            raise ValueError("命令格式不正确。")
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = [command]
        if not any(str(prefix) in token or re.search(r"(?:^|\.\./|\$\w+/|\}/)tasks(?:/|$)", token)
                   for token in tokens):
            return None
        if args.get("required_env") or args.get("env_hints"):
            raise ValueError("任务只读查询不能注入环境变量。")
        path, operation, git = qa_task_command(command)
    elif name not in FILES:
        return None
    elif not isinstance(path, str):
        raise ValueError("文件路径格式不正确。")
    elif not PurePosixPath(path).is_relative_to(prefix):
        if path.startswith("//"):
            raise ValueError("请使用规范绝对路径。")
        if name in {"glob", "grep"}:
            pattern = str(args.get("pattern" if name == "glob" else "glob") or "")
            if str(prefix) in pattern or ".." in PurePosixPath(pattern).parts:
                raise ValueError("请在 path 中指定任务目录，匹配模式不能跨目录。")
        return None
    target = PurePosixPath(path)
    if (not target.is_relative_to(prefix) or str(target) != path.rstrip("/") or ".." in target.parts
            or any(p in {".git", ".secrets", ".git-credentials"} for p in target.parts)):
        raise ValueError("请使用完整的任务绝对路径，不允许访问 Git 元数据或跨目录。")
    parts = target.relative_to(prefix).parts
    if len(parts) < 2 or not all(re.fullmatch(r"[1-9][0-9]{0,17}", p) for p in parts[:2]):
        raise ValueError("请从 getWorkTask 确认任务和仓库目录。")
    task_id, repository_id = map(int, parts[:2])
    keys = [key for key, b in session.repositories.items() if b.repository_id == repository_id]
    key = args.get("session_repo_id")
    if len(keys) != 1 or (key is not None and (type(key) is not int or key != keys[0])) or "task_id" in args:
        raise BindingError("REPOSITORY_MISMATCH", "任务路径和本会话仓库不一致。")
    if operation not in {"ls", "read_file", "glob", "grep", "git"}:
        raise BindingError("READ_ONLY", "QA 任务工作区只读，修改请交给 Coding。")
    if git and len(parts) != 2:
        raise ValueError("Git 查询必须使用任务仓库根目录。")
    options = {}
    if name != "execute":
        schemas = {"read_file": ReadFileSchema, "ls": LsSchema, "grep": GrepSchema, "glob": GlobSchema}
        try:
            options = schemas[name].model_validate(args, strict=True).model_dump(exclude={"path", "file_path"})
        except ValidationError as exc:
            raise BindingError("INVALID_ARGUMENTS", "任务文件查询参数不正确。") from exc
        if options.get("offset", 0) < 0 or not 1 <= options.get("limit", 100) <= 200:
            raise ValueError("读取起点不能为负，每次读取 1 到 200 行。")
    return TaskRead(prefix.joinpath(*parts[:2]), task_id, keys[0], operation,
                    str(PurePosixPath(*parts[2:])), options, git)


def snapshot_directory(command: str) -> str | None:
    paths = set(re.findall(r"/tmp/aih-pr-review-[0-9a-f]{32}", command))
    if len(paths) > 1:
        raise BindingError("REPOSITORY_MISMATCH", "一次调用只能读取一个审查快照。")
    return next(iter(paths), None)


async def resolve_resource(turn, settings, role, name, args, *, check_under_lock=False):
    session, _ = turn.base_workspace
    service = turn.binding_service
    if role == "qa" and name in FILES | {"execute"}:
        query = qa_task_read(session, PurePosixPath(settings.sandbox_project_dir), name, args)
        if query:
            if not service:
                raise BindingError("WORKSPACE_UNAVAILABLE", "无法核验任务访问权限。")
            return query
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
    if not base:
        return await service.prepare(
            turn, key, existing=existing, check_under_lock=check_under_lock,
            source_checks=coder_sources(turn) if role == "coder" else None,
        )
    return await service.prepare(turn, key, base=base, existing=existing)
