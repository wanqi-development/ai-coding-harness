"""按智能体划分的边界：哪些工具不给它、它能往哪些目录写。

``safety/permissions.py`` 管**与智能体无关的底线**（凭据、提权、毁机器）；这里管
**每个智能体自己的活动范围**。范围这份只在 ``BoundaryMiddleware`` 上落地：只有它知道
「当前是哪个智能体」—— ``OpenSandboxBackend`` 是**会话级共享**的（一个会话一个后端，
同一会话里换形态不重建），把按角色的范围挂在它上面等于给两个角色判同一个范围；何况
``aexecute`` 只看得到 ``execute``，管不住 ``read_file`` / ``ls`` 这类文件接口的调用。
底线另说：它与会话绑定也成立，所以 ``aexecute`` 上还有一道，那是纵深，不是这里的替代。

**为什么不用上游机制**：``FilesystemMiddleware(_permissions=…)`` 与
``SubAgent["permissions"]`` 在后端 ``supports_execution`` 时直接 ``NotImplementedError``
（``OpenSandboxBackend`` 继承 ``BaseSandbox``，正是这种），而且它只覆盖 fs 工具的读写、
管不到 ``execute``；``HarnessProfile.excluded_tools`` 的键是**模型**，主控与 planner
共用一个模型，表达不了「按角色」。所以这里自己判。

**为什么还要有用提示词**：提示词是「劝它别选」，这里是「选了也不执行」。两条都留 ——
前者省一轮往返，后者是真边界。仓库一贯的取舍是先撤掉选项（见 ``profiles.py`` 开头），
这也是 ``BoundaryMiddleware`` 既隐藏工具又拦截调用的原因。

**已知缺口（都是「反滑不反敌」的自觉取舍，不是遗漏）**：

- ``cd`` 到了我们判不出的地方（``cd $DIR`` / ``cd ~``）或整条命令没有 ``cd`` 时，
  **相对路径放过**：沙箱当前工作目录我们不知道，硬判会误伤大量正当命令。落在
  ``/`` 或家目录的写没有读方、随沙箱一起销毁，代价小。
- ``~`` 开头的目标同上（没展开，判不出落点）。
- 管道与间接执行（``find … | xargs rm``、``base64 -d | sh``、脚本套一层）判不出来。
  真正不可挽回的那批由 ``permissions.py`` 的底线兜。

这里的函数都是纯函数（只读参数、无副作用），判定结果由中间件落地。
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ai_coding_harness.constants import paths

if TYPE_CHECKING:
    from ai_coding_harness.config import Settings

# 目录名 → ``Settings`` 上的属性名（沙箱内路径可配，不写死）
_DIR_ATTRS: dict[str, str] = {
    "project": "sandbox_project_dir",
    "tmp": "sandbox_tmp_dir",
    "output": "sandbox_output_dir",
    "review": "sandbox_review_dir",
}
# 取不到配置时的落点（与 ``config.py`` 的默认值一致）
_DEFAULT_ROOTS: dict[str, str] = {
    "project": paths.SANDBOX_PROJECT_DIR,
    "tmp": paths.SANDBOX_TMP_DIR,
    "output": paths.SANDBOX_OUTPUT_DIR,
    "review": paths.SANDBOX_REVIEW_DIR,
}

# 任何智能体都不许写：凭据、注入的资产（skills / policies 是平台按仓库内容铺进去的，
# 让它改等于让模型改自己的规则）、askpass 所在的目录。
PROTECTED_WRITE = (
    paths.SANDBOX_SECRETS_DIR,
    paths.SANDBOX_SKILLS_DIR,
    paths.SANDBOX_POLICIES_DIR,
    "/usr/local/sbin",
    paths.SKILL_CREATOR_GUIDES_DIR,
    paths.SKILL_CREATOR_REFERENCES_DIR,
)
# 读方向的底线。只列这几个**确定的凭据落点**，不做通用读范围 —— 收窄读取会误伤
# `cat /etc/os-release`、`git --version`、`pip list` 这类正当命令，收益却近乎为零。
# 走 ``execute`` 的那条路由 ``permissions.py`` 的凭据规则兜。
PROTECTED_READ = (
    paths.SANDBOX_SECRETS_DIR,
    "/usr/local/sbin/git-askpass",
)
# 写目标里的豁免：临时区与设备文件。``/tmp`` 随沙箱销毁、没有读方，逐角色计较没意义。
WRITE_EXEMPT = (
    "/dev/null",
    "/dev/stdout",
    "/dev/stderr",
    "/dev/tty",
    "/dev/fd",
    paths.SYSTEM_TMP_DIR,
)

# fs 工具的路径入参（与 ``deepagents`` 的 schema 同名；见各工具的 args_schema）
_READ_ARGS: dict[str, tuple[str, ...]] = {
    "ls": ("path",),
    "read_file": ("file_path",),
    "glob": ("path",),
    "grep": ("path",),
}
_WRITE_ARGS: dict[str, tuple[str, ...]] = {
    "write_file": ("file_path",),
    "edit_file": ("file_path",),
}

# 会落盘的写动词。``sed`` / ``perl`` 要带 ``-i`` 才算写，单独处理。
_WRITE_VERBS = frozenset(
    {
        "chmod",
        "chown",
        "cp",
        "dd",
        "install",
        "ln",
        "mkdir",
        "mv",
        "patch",
        "rm",
        "rmdir",
        "rsync",
        "tar",
        "tee",
        "touch",
        "truncate",
        "unzip",
    }
)
_INPLACE_VERBS = frozenset({"sed", "perl"})
# 真正干活的是它后面那个词（``nohup rm x`` / ``xargs rm x``）
_PREFIX_WORDS = frozenset({"command", "env", "nohup", "time", "xargs"})

#: 会改仓库的 git 指令。只列的这几个是**写**：``log`` / ``diff`` / ``show`` / ``status``
#: 这些读命令不在其中。``branch`` 单独判（不带 -d/-m 时只是列分支）。
_GIT_WRITE_VERBS = frozenset(
    {
        "add",
        "am",
        "apply",
        "checkout",
        "cherry-pick",
        "clean",
        "commit",
        "config",
        "merge",
        "mv",
        "pull",
        "push",
        "rebase",
        "reset",
        "restore",
        "rm",
        "stash",
        "switch",
        "tag",
    }
)
#: 会就地改文件的开关（``ruff check --fix`` / ``prettier --write``）
_WRITE_FLAGS = frozenset({"--fix", "--in-place", "--write"})
#: 默认就写文件的格式化工具（``--check`` / ``--diff`` 时不写）
_WRITE_DEFAULT_TOOLS = frozenset({"black", "gofmt", "rustfmt"})

#: 装依赖。**只在 /tmp 的仓库副本里允许**（见 ``AgentPolicy.check_command``）：
#: 直接往 ``/ai_coding/project`` 里装会把 node_modules / .venv / lockfile 改动留在仓库里，
#: 而这两个形态没有清理它们的写权限。
_INSTALL_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"(?:"
    r"(?:pip3?|python3?(?:\.\d+)?\s+-m\s+pip)\s+install\b"
    r"|npm\s+(?:install|i|ci|add)\b"
    r"|pnpm\s+(?:install|add)\b"
    r"|yarn\s+(?:install|add)\b"
    r"|poetry\s+(?:install|add)\b"
    r"|uv\s+(?:pip\s+)?install\b"
    r"|go\s+mod\s+download\b"
    r"|mvn\b[^;&|]*\bdependency\b"
    r")",
    re.IGNORECASE,
)

#: 允许装依赖的形态（qa 可以跑测试，缺依赖时允许装，
#: 但必须落在 /tmp 的副本里 —— 项目目录里不留东西，「清理」就变成结构性的而不是靠自觉）。
_INSTALL_OK = frozenset({"qa"})

_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 路径样子的 token：不含引号、``$``、``=``、括号、逗号等「不是路径」的字符。
# 通配符留着 —— ``build/*`` 是实打实的写目标，取到第一个通配符为止的字面前缀再判。
_TOKEN = re.compile(r"^[A-Za-z0-9._/@+~?*\[\]{}^-]+$")
_GLOB_CHARS = "*?[]{}"
_REDIRECT = re.compile(r"(?:^|[^>])>>?\s*([^\s;&|><]+)")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
# Inline probes are common during QA. Catch direct writes that have no shell
# redirection, including probes passed to the interpreter on stdin.
_PROBE_WRITE = re.compile(
    r"""\bopen\s*\([^,\n]*,\s*(?:mode\s*=\s*)?['"][rwaxbt+]*[wax+]|"""
    r"\b(?:write_text|write_bytes|writeFile(?:Sync)?|appendFile(?:Sync)?|unlink|rmtree|rename|touch)\s*\("
)


@dataclass(frozen=True)
class AgentPolicy:
    """一个智能体的活动范围：能写哪些目录、哪些工具不给它。

    ``write_roots`` 为空 = 这个角色不写文件（写工具同时也进 ``hidden_tools``，
    提示词里也不再出现写文件的说法）。
    """

    name: str
    write_roots: tuple[str, ...] = ()
    hidden_tools: frozenset[str] = frozenset()
    #: 这个角色能不能改**任务仓库**（由 ``write_roots`` 里有没有 project 推出）
    writes_project: bool = False
    #: 项目目录的绝对路径（拒绝文案里要说清「不要写进哪」）
    project_root: str = ""
    #: 缺依赖时允不允许装（装的位置由 ``check_command`` 限制在 /tmp）
    allow_install: bool = False
    read_roots: tuple[str, ...] = ()
    execution_cwd: str | None = None

    def check_tool(self, tool_name: str, args: Mapping[str, Any]) -> str | None:
        """返回拒绝原因；``None`` 表示放行。"""
        if tool_name in self.hidden_tools:
            return f"{self.name} 不使用 {tool_name}"
        for key in _READ_ARGS.get(tool_name, ()):
            value = args.get(key)
            if isinstance(value, str):
                path = posixpath.join(self.execution_cwd or "", value)
                if _under_any(_norm(path), PROTECTED_READ):
                    return f"{self.name} 不允许访问 {value}"
            if (
                self.name == "skill-creator"
                and (
                    not isinstance(value, str)
                    or not _under_any(_norm(value), (
                        self.project_root,
                        paths.SKILL_CREATOR_GUIDES_DIR,
                        paths.SKILL_CREATOR_REFERENCES_DIR,
                        *self.write_roots,
                        *self.read_roots,
                    ))
                )
            ):
                return "请指定业务仓库、Skill 创作资料或当前会话草稿中的路径"
        if tool_name == "execute":
            command = args.get("command")
            return self.check_command(command) if isinstance(command, str) else None
        targets = write_targets(tool_name, args)
        if targets is None:
            return None
        return self._check_targets(targets)

    def check_command(self, command: str) -> str | None:
        """``execute`` 的命令文本要过的那几道（写目录之外的部分）。

        顺序：git 写 → 就地改文件 → 装依赖（位置）→ 普通写目标。
        """
        if not self.writes_project:
            verb = _git_write_verb(command)
            if verb:
                return f"{self.name} 不改仓库：{verb} 是写操作（本轮只读）"
            flag = _write_flag(command)
            if flag:
                return f"{self.name} 不改仓库：{flag} 会就地改文件（本轮只读）"
        for cwd, segment in _install_segments(command):
            if self.writes_project:
                continue
            if not self.allow_install:
                return f"{self.name} 不装依赖：{brief_command(segment)}"
            if cwd is None or not _under_any(cwd, (paths.SYSTEM_TMP_DIR,)):
                return (
                    f"{self.name} 装依赖要落在 /tmp 的仓库副本里（先 `cd /tmp/…`）；"
                    f"不要写进 {self.project_root or paths.SANDBOX_PROJECT_DIR}"
                )
        if self.name == "qa":
            if _PROBE_WRITE.search(command) and re.search(
                r"(?:^|[;&|\n])\s*(?:[\w./-]+/)?(?:python[\d.]*|node)\s", command,
            ):
                return "QA 的临时探针只用于读取，请使用只读查询"
            try:
                return self._check_targets(_qa_write_targets(command, self.project_root))
            except ValueError:
                return "QA 无法确定命令的写入位置，请改用明确的只读查询"
        return self._check_targets(command_write_targets(command, cwd=self.execution_cwd))

    def _check_targets(self, targets: list[str]) -> str | None:
        """写目标逐个判：平台资产谁都不许写，其余按各自的写根。"""
        for target in targets:
            if self.name == "qa" and _under_any(target, (self.project_root,)):
                return f"QA 工作区只读，不允许写入 {target}"
            if _under_any(target, PROTECTED_WRITE):
                return f"{self.name} 不允许写入 {target}"
            if self.name != "skill-creator" and _under_any(target, WRITE_EXEMPT):
                continue
            if not self.write_roots:
                return f"{self.name} 不写文件（试图写 {target}）"
            if not _under_any(target, self.write_roots):
                return (
                    f"{self.name} 只能写入 {'、'.join(self.write_roots)}，"
                    f"{target} 不在其中"
                )
        return None


def policy_for(
    name: str, settings: Settings | None = None, *, skill_draft_root: str | None = None,
    skill_import_root: str | None = None, project_root_override: str | None = None,
) -> AgentPolicy:
    """取某个智能体的策略。

    ``name`` 是**装配名**：主控用形态名（``orchestrate`` / ``plan`` / …，见
    ``profiles.py``），子智能体用角色名（``planner`` / ``coder`` / ``reviewer``）。

    不认识的名字按**最保守**处理（不写文件）：新加角色忘了登记时，代价是它写不了文件、
    在工具返回里看到理由 —— 比默默拿到全目录写权限小得多。
    """
    entry = _ROOTS.get(name)
    if name == "qa":
        project_root_override = _root("project", settings)
    project_root = project_root_override or _root("project", settings)
    if name == "skill-creator":
        return AgentPolicy(
            name=name, project_root=project_root,
            write_roots=(skill_draft_root,) if skill_draft_root else (),
            read_roots=(skill_import_root,) if skill_import_root else (),
            hidden_tools=frozenset({"execute", "task"}),
        )
    if entry is None:
        return AgentPolicy(name=name, project_root=project_root)
    roots = tuple(project_root if key == "project" else _root(key, settings) for key in entry[0])
    return AgentPolicy(
        name=name,
        write_roots=roots,
        hidden_tools=entry[1],
        writes_project=name != "qa" and project_root in roots,
        project_root=project_root,
        execution_cwd=project_root_override,
        allow_install=name in _INSTALL_OK,
    )


# 装配名 → (可写目录的键, 不给的工具)。主控那几个形态与子智能体三个角色共处一张表：
# 名字在整个仓库里唯一，分两张表只会让人猜「主控的 plan 和子智能体的 planner 是不是
# 一回事」。
_ROOTS: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    # 主控（多智能体形态）：写码一律派 coder，主控不给 edit_file / write_file；
    # execute 只用于主控诊断和验证，仓库与 Git 写操作由 coder 执行。
    "orchestrate": (("tmp", "review"), frozenset({"edit_file", "write_file"})),
    # 规划能力的代码访问通过只读工具完成。
    "planning": ((), frozenset({"edit_file", "write_file", "execute"})),
    # 问答：产出只进回复，**一个文件都不落**（与 planner 同形：写根置空 + 撤掉写工具）。
    # 曾经留着 output 的写根，附一句提示词例外「只有用户明确要文件时才写入」—— 2026-09-22
    # 那轮就是照例外走的：用户说「给我一份仓库记忆文件」，它把记忆整篇复制进 output，再回一句
    # 「已写入 + 路径」。「这一轮没有交付物，只有回答」只靠劝，会被一行例外吃掉，所以这里撤选项。
    # `write_todos` 也撤掉 —— 一轮问答没有多步进度可报，清单只会多出一份「查一下、答一下」的
    # 空转（提示词里对应那一段也摘了，见 `prompts.TODO_PROMPT`）。
    # 合并原 analysis 后，允许在 tmp 落取证台账；任务代码与 output 仍不可写。
    "qa": (("tmp",), frozenset({"write_todos", "write_file", "edit_file", "openWorkTask", "sync_repo_code"})),
    # 子智能体 planner：方案写库，不再落文件（写文件等于同一件事记两遍）
    "planner": ((), frozenset({"write_file", "edit_file"})),
    # 子智能体 coder：只动工程目录与临时区
    "coder": (("project", "tmp"), frozenset()),
    # 子智能体 reviewer：审查原文与临时区
    "reviewer": (("review", "tmp"), frozenset()),
}


def _root(key: str, settings: Settings | None) -> str:
    """沙箱内目录：优先取配置（用户可能改过），取不到用默认值。"""
    if settings is not None:
        value = getattr(settings, _DIR_ATTRS[key], None)
        if isinstance(value, str) and value:
            return _norm(value)
    return _DEFAULT_ROOTS[key]


def _norm(path: str) -> str:
    """归一：去掉尾斜杠、消掉 ``..``（``/a/../b`` 得先归一才判得出落点）。"""
    if not path:
        return path
    return posixpath.normpath(path)


def _under_any(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)


def _path_like(token: str) -> bool:
    """这个 token 像不像一个路径。

    滤掉的都是「肯定不是路径」的：开关（``-rf``）、权限位（``755``）、含 ``$`` 或引号
    的（展开与拼接的结果我们判不出）。
    """
    if token.startswith("-") or token.isdigit():
        return False
    return bool(_TOKEN.match(token))


def _literal(token: str) -> str:
    """通配符之前的那段字面前缀：``build/*`` → ``build/``，``/a/*.md`` → ``/a/``。"""
    for index, char in enumerate(token):
        if char in _GLOB_CHARS:
            return token[:index] or "/"
    return token


def _strip_heredocs(command: str) -> str:
    """丢掉 heredoc 的正文。

    正文是**要写进文件的内容**，不是要执行的命令 —— 里面出现 ``> /var/log/x`` 这类
    字符串是常态（写 Dockerfile、写脚本），留着会把正当写入判成越界。
    """
    lines = command.split("\n")
    kept: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        kept.append(line)
        index += 1
        match = _HEREDOC.search(line)
        if match is None:
            continue
        marker = match.group(2)
        while index < len(lines):
            body = lines[index]
            index += 1
            if body.strip() == marker:
                break
    return "\n".join(kept)


def _segments(text: str) -> list[str]:
    """按 ``;`` / ``&`` / ``|`` / 换行切段，**引号里的不算**。

    ``sed -i 's|/a|/b|' file`` 里的 ``|`` 是 sed 的分隔符，不是管道 —— 按字符硬切会把
    这条命令切成三段，写目标 ``file`` 就丢了（实测）。
    """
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
    return out


def _unquoted(text: str) -> str:
    """把引号包起来的部分换成空格：``echo "x > /a"`` 里的 ``>`` 不是重定向。

    只在找重定向目标时用 —— 判写动词时引号里的内容是参数，得留着（见 ``_segments``）。
    """
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _verb_tokens(tokens: list[str]) -> list[str]:
    """跳过前置赋值与 ``env`` / ``nohup`` 这类包装词，剩下从动词开始的参数。"""
    index = 0
    while index < len(tokens) and _ASSIGN.match(tokens[index]):
        index += 1
    if index < len(tokens) and tokens[index].lstrip("(){}!") in _PREFIX_WORDS:
        index += 1
    return tokens[index:]


def brief_command(text: str, limit: int = 60) -> str:
    """把命令压成一行给拒绝文案用（太长的整段贴回去没人看）。"""
    one = " ".join(text.split())
    return one[:limit] + ("…" if len(one) > limit else "")


def _git_write_verb(command: str) -> str | None:
    """命令里有没有**会改仓库**的 git 指令；有就返回 ``git <verb>``。

    只看每段命令的动词位置（跳过 ``-C <path>`` / ``-c k=v``），所以
    ``git log --grep "git commit"`` 不会误命中引号里的字样。
    """
    for segment in _segments(command):
        tokens = _verb_tokens(segment.split())
        if not tokens or tokens[0] != "git":
            continue
        index = 1
        while index < len(tokens) and tokens[index].startswith("-"):
            index += 2 if tokens[index] in ("-C", "-c") else 1
        if index >= len(tokens):
            continue
        verb = tokens[index]
        if verb == "branch":
            # 光 ``git branch`` 是列分支；带 -d / -D / -m / -M 才是写
            if not any(t.startswith(("-d", "-D", "-m", "-M")) for t in tokens[index + 1 :]):
                continue
            return "git branch"
        if verb in _GIT_WRITE_VERBS:
            return f"git {verb}"
    return None


def _write_flag(command: str) -> str | None:
    """命令里有没有「就地改文件」的开关或默认写文件的格式化工具。"""
    for segment in _segments(command):
        tokens = _verb_tokens(segment.split())
        if not tokens:
            continue
        verb, rest = tokens[0], tokens[1:]
        for token in rest:
            if token in _WRITE_FLAGS:
                return token
        if verb in _WRITE_DEFAULT_TOOLS:
            if verb == "gofmt":
                if "-w" in rest:
                    return "gofmt -w"
                continue
            # black / rustfmt：--check / --diff 只检查，不写
            if "--check" in rest or "--diff" in rest:
                continue
            return verb
    return None


def _install_segments(command: str) -> list[tuple[str | None, str]]:
    """命令里的装依赖段落，带上**它执行时所在的目录**（只认绝对 ``cd``，与写目标同口径）。"""
    cwd: str | None = None
    found: list[tuple[str | None, str]] = []
    for segment in _segments(command):
        tokens = segment.split()
        if not tokens:
            continue
        head = _verb_tokens(tokens)
        if head and head[0] == "cd":
            target = next((t for t in head[1:] if not t.startswith("-")), None)
            if target is not None and target.startswith("/"):
                cwd = _norm(target)
            continue
        if _INSTALL_RE.match(segment.strip()):
            found.append((cwd, segment.strip()))
    return found


def _segment_targets(tokens: list[str], *, parsed: bool = False) -> list[str]:
    """一段命令（``;`` / ``&&`` / ``|`` 之间）会写到哪些路径。"""
    args = _verb_tokens(tokens)
    if not args:
        return []
    verb = args[0].lstrip("(){}!")
    rest = args[1:]
    if parsed:
        verb = posixpath.basename(verb)
    candidates = [t for t in rest if not t.startswith("-")] if parsed else [t for t in rest if _path_like(t)]
    if verb in _INPLACE_VERBS:
        if not any(flag.startswith("-i") for flag in rest):
            return []  # 不加 -i 是只读
        # 只认最后一个 token：``sed -i 's|/a|/b|' file`` 里脚本本身含斜杠与引号
        return candidates[-1:]
    if verb not in _WRITE_VERBS:
        return []
    if verb in {"cp", "ln", "rsync"}:
        # 只有**目标**是写；源是只读的。把源也当写目标会让「复制到 /tmp 再跑测试」
        # 这种正当命令被拒（``cp -a /ai_coding/project /tmp/v``）。
        if "-t" in rest:
            index = rest.index("-t")
            return [rest[index + 1]] if index + 1 < len(rest) else []
        return candidates[-1:]
    if verb == "dd":
        return [target[3:] for target in rest if target.startswith("of=")]
    return candidates


def _qa_write_targets(command: str, cwd: str) -> list[str]:
    """Resolve quoted workspace paths and redirections at each command's own cwd."""
    found = []
    for segment in _segments(_strip_heredocs(command)):
        lexer = shlex.shlex(segment, posix=True, punctuation_chars=">")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens, redirects = [], []
        for token in lexer:
            if token in {">", ">>"}:
                target = next(lexer, None)
                if target is not None:
                    redirects.append(target)
            else:
                tokens.append(token)
        head = _verb_tokens(tokens)
        for target in redirects + _segment_targets(tokens, parsed=True):
            if any(char in target for char in "$`~"):
                raise ValueError("dynamic write target")
            found.append(_norm(posixpath.join(cwd, _literal(target))))
        if not head:
            continue
        if head[0] == "find" and "-delete" in head:
            raise ValueError("recursive deletion")
        if head[0] == "cd" and len(head) > 1:
            cwd = _norm(posixpath.join(cwd, head[-1]))
        elif posixpath.basename(head[0]) in {"bash", "sh", "dash", "zsh"} and "-c" in head:
            index = head.index("-c") + 1
            if index < len(head):
                found.extend(_qa_write_targets(head[index], cwd))
    return found


def _resolve(target: str, cwd: str | None) -> str | None:
    """相对路径按最近一次 ``cd`` 的落点展开；判不出落点时返回 ``None``（放过）。"""
    if target.startswith("/"):
        return _norm(target)
    if target.startswith("~") or cwd is None:
        return None
    return _norm(posixpath.join(cwd, target))


def command_write_targets(command: str, *, cwd: str | None = None) -> list[str]:
    """一条 shell 命令会写到的路径（绝对值）。

    只看得出**直接**写：写动词后面的参数、重定向目标。管道与间接执行看不出，见模块
    开头的已知缺口。
    """
    text = _strip_heredocs(command)
    found: list[str] = []
    for segment in _segments(text):
        tokens = segment.split()
        if not tokens:
            continue
        head = _verb_tokens(tokens)
        if head and head[0] == "cd":
            target = next((t for t in head[1:] if not t.startswith("-")), None)
            if target is not None and target.startswith("/"):
                cwd = _norm(target)
            continue
        for raw in _segment_targets(tokens):
            resolved = _resolve(_literal(raw), cwd)
            if resolved is not None:
                found.append(resolved)
    for raw in _REDIRECT.findall(_unquoted(text)):
        if not _path_like(raw):
            continue
        resolved = _resolve(_literal(raw), cwd)
        if resolved is not None:
            found.append(resolved)
    return found


def write_targets(tool_name: str, args: Mapping[str, Any]) -> list[str] | None:
    """这个工具调用会写到的路径；``None`` 表示它不涉及写。"""
    for key in _WRITE_ARGS.get(tool_name, ()):
        value = args.get(key)
        if value and isinstance(value, str):
            return [_norm(value)]
    if tool_name == "execute":
        command = args.get("command")
        return command_write_targets(command) if isinstance(command, str) else []
    return None


def qa_task_command(command: str) -> tuple[str, str, list[str]]:
    """Parse one read. Never pass the supplied command to a shell."""
    denied = "任务工作区只允许单次读取文件或查询 Git 状态、差异和历史。修改请交给 Coding。"
    if re.search(r"[\x00-\x1f;&|<>$()\\\x60]", command):
        raise ValueError(denied)
    words = shlex.split(command)
    if len(words) == 2 and words[0] in {"ls", "cat"}:
        return words[1], "ls" if words[0] == "ls" else "read_file", []
    if len(words) < 4 or words[:2] != ["git", "-C"]:
        raise ValueError(denied)
    directory, verb, *args = words[2:]
    options = {
        "status": {"--short", "-s", "--branch", "-b", "-sb", "--porcelain", "--untracked-files=all"},
        "diff": {"--stat", "--name-only", "--name-status", "--cached", "--staged", "HEAD"},
        "log": {"--oneline", "--stat", "--name-only", "--no-merges"},
    }
    if verb not in options or len(args) > 12:
        raise ValueError(denied)
    for arg in args:
        if arg in options[verb] or (verb == "log" and re.fullmatch(r"-(?:n)?[1-9]\d?", arg)):
            continue
        raise ValueError(denied)
    return directory, "git", [verb, *args]
