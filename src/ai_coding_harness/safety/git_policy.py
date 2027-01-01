"""Normalize Git commands and classify them as allow / approval / deny.

This is intentionally a policy engine, not a sandbox. It prevents accidental
destructive commands issued by the agent. The shell sandbox remains responsible
for adversarial isolation.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Literal

DecisionLevel = Literal["allow", "approval", "deny"]

_LEVEL_ORDER: dict[DecisionLevel, int] = {"allow": 0, "approval": 1, "deny": 2}


@dataclass(frozen=True)
class GitPolicyDecision:
    level: DecisionLevel
    action: str = ""
    reason: str = ""
    risk: str = ""
    targets: tuple[str, ...] = ()
    preview_commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ParsedGit:
    raw: str
    argv: tuple[str, ...]
    subcommand: str
    args: tuple[str, ...]


def _segments(text: str) -> list[str]:
    """Split shell operators while preserving quoted separators."""
    out: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
            current.append(char)
        elif char == "\\" and index + 1 < len(text):
            current.extend((char, text[index + 1]))
            index += 1
        elif char in ";&|\n":
            out.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    out.append("".join(current))
    return [part.strip() for part in out if part.strip()]


def _tokens(segment: str) -> tuple[str, ...]:
    try:
        return tuple(shlex.split(segment, posix=True))
    except ValueError:
        # Incomplete quoting cannot be normalized safely. Treat it as opaque so
        # the policy can fail closed if the segment mentions Git.
        return ()


def _skip_prefix(tokens: tuple[str, ...]) -> tuple[str, ...]:
    index = 0
    while index < len(tokens) and (
        "=" in tokens[index]
        and tokens[index].split("=", 1)[0].replace("_", "").isalnum()
    ):
        index += 1
    while index < len(tokens) and tokens[index] in {"command", "nohup", "time"}:
        index += 1
    if index < len(tokens) and tokens[index] == "env":
        index += 1
        while index < len(tokens) and (
            tokens[index].startswith("-")
            or (
                "=" in tokens[index]
                and tokens[index].split("=", 1)[0].replace("_", "").isalnum()
            )
        ):
            index += 1
    return tokens[index:]


def _nested_commands(segment: str) -> list[str]:
    tokens = _skip_prefix(_tokens(segment))
    if not tokens:
        return [segment]
    if posixpath.basename(tokens[0]) in {"sh", "bash", "zsh", "dash"} and "-c" in tokens[1:]:
        index = tokens.index("-c", 1)
        if index + 1 < len(tokens):
            return [tokens[index + 1]]
    return [segment]


def _parse_git(segment: str) -> _ParsedGit | None:
    tokens = _skip_prefix(_tokens(segment))
    if not tokens or tokens[0] not in {"git", "/usr/bin/git", "/bin/git"}:
        return None
    index = 1
    prefix: list[str] = ["git"]
    while index < len(tokens) and tokens[index].startswith("-"):
        token = tokens[index]
        prefix.append(token)
        if token in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}:
            if index + 1 >= len(tokens):
                return None
            prefix.append(tokens[index + 1])
            index += 2
        elif token.startswith(("--git-dir=", "--work-tree=", "--namespace=")):
            index += 1
        else:
            index += 1
    if index >= len(tokens):
        return None
    prefix.extend(tokens[index:])
    return _ParsedGit(
        raw=segment,
        argv=tuple(prefix),
        subcommand=tokens[index],
        args=tokens[index + 1 :],
    )


def _normalise_ref(value: str) -> str:
    ref = value.strip()
    ref = ref.removeprefix("+")
    ref = ref.removeprefix(":")
    ref = ref.removeprefix("refs/heads/")
    if "/" in ref and ref.split("/", 1)[0] in {"origin", "upstream"}:
        ref = ref.split("/", 1)[1]
    return ref


def _is_protected(value: str, protected: set[str]) -> bool:
    return _normalise_ref(value) in protected


def _path_inside(value: str, repo_root: str) -> bool:
    if value.startswith("~"):
        return False
    root = posixpath.normpath(repo_root)
    target = posixpath.normpath(
        value if value.startswith("/") else posixpath.join(root, value)
    )
    return target == root or target.startswith(root.rstrip("/") + "/")


def _path_operands(args: tuple[str, ...]) -> tuple[str, ...]:
    if "--" in args:
        return tuple(args[args.index("--") + 1 :])
    return tuple(
        token
        for token in args
        if not token.startswith("-")
        and ("/" in token or token.startswith(".") or "." in token)
    )


def _has_force_flag(args: tuple[str, ...]) -> bool:
    return any(
        token in {"-f", "--force", "--force-with-lease"}
        or token.startswith("--force-with-lease=")
        or (token.startswith("-") and not token.startswith("--") and "f" in token[1:])
        for token in args
    )


def _deny(
    reason: str,
    *,
    action: str,
    risk: str = "",
    targets: tuple[str, ...] = (),
) -> GitPolicyDecision:
    return GitPolicyDecision("deny", action, reason, risk, targets)


def _approval(
    reason: str,
    *,
    action: str,
    risk: str,
    targets: tuple[str, ...] = (),
    preview_commands: tuple[str, ...] = (),
) -> GitPolicyDecision:
    return GitPolicyDecision(
        "approval",
        action,
        reason,
        risk,
        targets,
        preview_commands,
    )


def _push(args: tuple[str, ...], branch: str | None, protected: set[str]) -> GitPolicyDecision:
    refs = [arg for arg in args if not arg.startswith("-")]
    options = [arg for arg in args if arg.startswith("-")]
    lease = "--force-with-lease" in options
    if any(opt in {"-f", "--force"} for opt in options) or any(ref.startswith("+") for ref in refs):
        return _deny("禁止裸强推", action="push", risk="force_push")
    if (len(refs) != 2 or refs[0] != "origin"
            or any(opt not in {"--force-with-lease", "--porcelain", "--dry-run", "-n", "-v", "--verbose"}
                   for opt in options)):
        return _deny("仅允许向 origin 显式推送一个任务分支，禁止删除、批量推送或设置上游", action="push")
    source, separator, target = refs[1].partition(":")
    target = (target if separator else source).removeprefix("refs/heads/")
    if (not branch or target != branch or _is_protected(target, protected)
            or source not in {branch, "refs/heads/" + branch, "HEAD"}
            or any(c in refs[1] for c in "$\x60*?[]{}~\\") or (source == "HEAD" and not separator)):
        return _deny("推送必须从当前任务分支或 HEAD 指向登记的任务分支", action="push")
    if lease:
        return _approval("将强制更新远端任务分支", action="push", risk="force_push", targets=(branch,))
    return GitPolicyDecision("allow", "push")


def _query(action: str, args: tuple[str, ...]) -> bool:
    if any(arg.startswith(("--output", "--ext-diff", "--textconv", "--open-files-in-pager")) for arg in args):
        return False
    if action == "worktree":
        return args[:1] == ("list",)
    if action == "branch":
        if (len(args) == 2 and args[0] in {"--merged", "--no-merged", "--contains", "--no-contains"}
                and not args[1].startswith("-")):
            return True
        return all(arg in {"--show-current", "--list", "-l", "-a", "-r", "-v", "-vv", "--all", "--remotes",
                           "--merged", "--no-merged", "--contains", "--no-contains"}
                   or arg.startswith(("--format=", "--sort="))
                   or ("--list" in args and not arg.startswith("-")) for arg in args)
    if action == "remote":
        return not args or args == ("-v",) or args[0] in {"get-url", "show"}
    if action == "config":
        return (args in {("--list",), ("-l",)} or
                (len(args) == 2 and args[0] in {"--get", "--get-all", "--get-regexp"} and not args[1].startswith("-")))
    if action == "symbolic-ref":
        return args in {("HEAD",), ("-q", "HEAD"), ("--short", "HEAD"), ("--quiet", "HEAD")}
    if action == "tag":
        return not args or (args[0] in {"-l", "--list"} and all(not a.startswith("-") for a in args[1:]))
    if action == "reflog":
        return not args or args[0] == "show"
    return action in {
        "status", "diff", "log", "show", "rev-parse", "ls-files", "diff-tree",
        "blame", "ls-tree", "rev-list", "shortlog", "describe", "merge-base",
        "show-ref", "cat-file", "grep", "name-rev", "for-each-ref", "diff-index", "diff-files",
        "check-ignore", "check-attr", "version", "whatchanged", "count-objects",
    }


def _evaluate_parsed(
    parsed: _ParsedGit,
    *,
    repo_root: str,
    protected_branches: set[str],
    branch: str | None,
    inspection: bool,
) -> GitPolicyDecision:
    action, args = parsed.subcommand, parsed.args
    if action == "push":
        push = _push(args, branch, protected_branches)
        if push.level == "deny":
            return push
    if not inspection:
        options = iter(parsed.argv[1 : -1 - len(args)])
        for opt in options:
            if opt in {"--no-pager", "--no-optional-locks", "--literal-pathspecs"}:
                continue
            if opt == "-C" and next(options, "") in {".", repo_root}:
                continue
            return _deny("禁止切换 Git 仓库或覆盖 Git 配置", action=action, risk="external_repository")
    if any((a.startswith("--no-v") and "--no-verify".startswith(a))
           or (a == "-n" and action == "commit") for a in args):
        return _deny("不允许绕过仓库 hooks", action=action, risk="hook_bypass")
    paths = _path_operands(args)
    for path in paths:
        if not _path_inside(path, repo_root):
            return _deny("Git 目标路径逃出仓库", action=action, risk="external_path", targets=(path,))
    if action == "push":
        return push
    if _query(action, args):
        return GitPolicyDecision("allow", action)
    if action == "checkout" and (args == (".",) or (args[:1] == ("--",) and len(args) > 1)):
        return _approval("将用索引内容覆盖指定文件", action=action, risk="overwrite_files", targets=paths)
    if action in {"fetch", "ls-remote"}:
        if (args[:1] == ("origin",) and len(args) <= 2
                and all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", ref) for ref in args[1:])):
            return GitPolicyDecision("allow", action)
        return _deny("只允许查询或抓取 origin，禁止指定写入引用", action=action)
    if action not in {"add", "rm", "mv", "commit", "clean", "reset", "restore", "merge", "cherry-pick",
                      "revert", "stash", "apply"}:
        return _deny("任务分支、引用、工作树与远端由系统管理，禁止此 Git 操作", action=action)
    if action == "stash" and args[:1] not in {("list",), ("show",), ("drop",), ("clear",)}:
        return _deny("禁止使用 stash 改变工作区或分支", action=action)
    if action == "apply" and any(a.startswith(("--unsafe", "--directory")) for a in args):
        return _deny("禁止将补丁定向到其他目录", action=action)

    if action == "clean":
        if _has_force_flag(args) or not any(a in {"--dry-run", "-n"} for a in args):
            preview = (f"git clean -ndx {_quote_paths(paths)}".strip(),)
            return _approval(
                "将删除未跟踪文件"
                + ("（包含 ignored 文件）" if any("x" in token for token in args if token.startswith("-")) else ""),
                action=action,
                risk="delete_untracked",
                targets=paths,
                preview_commands=preview,
            )
        return GitPolicyDecision("allow", action)

    if action == "reset":
        destructive = any(
            token.startswith("--") and len(token) > 2 and any(
                flag.startswith(token) for flag in ("--hard", "--keep", "--merge")
            ) for token in args
        )
        if destructive:
            return _approval(
                "将移动分支引用并可能覆盖本地改动",
                action=action,
                risk="discard_worktree",
                targets=paths,
            )
        return GitPolicyDecision("allow", action)

    if action == "restore":
        return _approval(
            "将用索引/HEAD/指定版本覆盖工作区文件",
            action=action,
            risk="overwrite_files",
            targets=paths,
        )

    if action == "stash" and any(token in {"drop", "clear"} for token in args[:1]):
        return _approval(
            "将丢弃 stash 保存的改动",
            action=action,
            risk="stash_delete",
        )

    if action == "commit" and any(a.startswith("--am") for a in args):
        return _approval(
            "将改写当前分支历史",
            action=action,
            risk="history_rewrite",
        )

    return GitPolicyDecision("allow", action)


def _quote_paths(paths: tuple[str, ...]) -> str:
    return " ".join(shlex.quote(path) for path in paths)


def _workspace_inspection(parsed: _ParsedGit, root: str, cwd: str) -> bool:
    """Allow Git inspection within the role's workspace root, including linked worktrees."""
    options = iter(parsed.argv[1 : -1 - len(parsed.args)])
    for option in options:
        if option in {"--no-pager", "--no-optional-locks"}:
            continue
        if option != "-C":
            return False
        target = next(options, "")
        cwd = posixpath.normpath(posixpath.join(cwd, target))
        if not _path_inside(cwd, root):
            return False
    return _query(parsed.subcommand, parsed.args)


def git_actions(command: str) -> set[str]:
    """Use the policy parser, including chained commands and shell wrappers."""
    actions = set()
    pending = list(_segments(command))
    while pending:
        segment = pending.pop()
        for nested in _nested_commands(segment):
            if nested != segment:
                pending.extend(_segments(nested))
            elif parsed := _parse_git(segment):
                actions.add(parsed.subcommand)
    return actions


def evaluate_git_command(
    command: str,
    *,
    repo_root: str,
    protected_branches: tuple[str, ...] = ("main", "master"),
    read_only: bool = False,
    workspace_inspection: bool = False,
    task_branch: str | None = None,
) -> GitPolicyDecision:
    """Classify all Git segments in a shell command by highest risk."""
    protected = {item.strip() for item in protected_branches if item.strip()}
    root = posixpath.normpath(repo_root)
    if (re.search(r"\bGIT_[A-Za-z0-9_]+\s*=", command)
            or re.search(r"(?:^|[\s/>'\"])(?:\.git|\.gitconfig)(?:[/\s'\";]|$)", command)
            or re.search(r"(?:\$\(|\x60)[^)]*\bgit\b|\bgit-[a-z]+\s", command)):
        return _deny("禁止直接操作 Git 元数据、环境覆盖或嵌入式 Git 命令", action="opaque_command")
    if "--force-with-lease" in command and (len(_segments(command)) != 1 or not _parse_git(command)):
        return _deny("带租约推送必须单独执行并重新核验远端", action="push")
    if "git" in command and re.search(
        r"(?:^|[\s;&|])(?:pushd|popd|env\s+(?:-C|--chdir)|(?:PATH|HOME|CDPATH|XDG_CONFIG_HOME)=)", command,
    ):
        return _deny("禁止临时切换 Git 执行路径或配置目录", action="opaque_cwd", risk="external_repository")
    current_root = root
    best = GitPolicyDecision("allow")
    seen_git = False

    pending = list(_segments(command))
    while pending:
        segment = pending.pop(0)
        for nested in _nested_commands(segment):
            if nested != segment:
                pending[0:0] = _segments(nested)
                continue
            tokens = _tokens(segment)
            if any({".git", ".gitconfig"} & set(token.split("/")) for token in tokens):
                return _deny("禁止直接操作 Git 元数据", action="metadata")
            segment_tokens = _skip_prefix(tokens)
            if segment_tokens and segment_tokens[0] == "cd":
                target = next(
                    (
                        token
                        for token in segment_tokens[1:]
                        if not token.startswith("-")
                    ),
                    "",
                )
                if "git" in command and (not target or any(ch in target for ch in "$`*?[]{}~")):
                    return _deny(
                        "无法可靠解析 cd 目标，不能在未知目录执行 Git",
                        action="opaque_cwd",
                        risk="external_repository",
                    )
                if target and not any(ch in target for ch in "$`"):
                    current_root = posixpath.normpath(
                        target
                        if target.startswith("/")
                        else posixpath.join(current_root, target)
                    )
                    if not _path_inside(current_root, root) and (not workspace_inspection or "git" in command):
                        return _deny(
                            f"命令切换到仓库外目录后执行 Git：{current_root}",
                            action="external_repository",
                            risk="external_repository",
                        )
                continue
            parsed = _parse_git(segment)
            if parsed is None:
                if segment_tokens == ("git", "--version"):
                    continue
                if re.search(r"\bgit(?:\s|$)", segment) or any(posixpath.basename(t) == "git" for t in segment_tokens):
                    return _deny(
                        "包含无法可靠解析的 Git 命令",
                        action="unknown",
                        risk="opaque_command",
                    )
                continue
            if not workspace_inspection and current_root != root and not _query(parsed.subcommand, parsed.args):
                return _deny("请从已绑定的仓库根执行 Git 写操作", action=parsed.subcommand)
            if workspace_inspection and not _workspace_inspection(parsed, root, current_root):
                return _deny("当前角色只允许在绑定工作区执行只读 Git 查询", action=parsed.subcommand)
            if read_only:
                allowed = {"status", "diff", "log", "show", "rev-parse", "ls-files", "diff-tree"}
                # The scheduler owns refs and config. Allow only inspections from the bound cwd.
                if (
                    parsed.subcommand not in allowed
                    or len(parsed.argv) != 2 + len(parsed.args)
                    or any(arg.startswith(("--output", "--ext-diff", "--textconv")) for arg in parsed.args)
                ):
                    return _deny("步骤内只允许读取 Git 状态，Git 写操作由平台负责", action=parsed.subcommand)
            seen_git = True
            decision = _evaluate_parsed(
                parsed,
                repo_root=root if workspace_inspection else current_root,
                protected_branches=protected,
                branch=task_branch,
                inspection=workspace_inspection,
            )
            if _LEVEL_ORDER[decision.level] > _LEVEL_ORDER[best.level]:
                best = decision
            if best.level == "deny":
                return best
    return best if seen_git else GitPolicyDecision("allow")


def configured_protected_branches() -> tuple[str, ...]:
    raw = os.getenv("GIT_PROTECTED_BRANCHES", "main,master")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


__all__ = [
    "DecisionLevel",
    "GitPolicyDecision",
    "configured_protected_branches",
    "evaluate_git_command",
]
