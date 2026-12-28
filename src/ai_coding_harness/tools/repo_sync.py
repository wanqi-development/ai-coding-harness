"""System-owned synchronization of read-only base checkouts."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path, PurePosixPath

from ai_coding_harness.safety.redact import redact
from ai_coding_harness.server.plan_worktree import repository_base, repository_clone_command

_SCRIPT = Path(__file__).with_name("_base_checkout.py").read_text(encoding="utf-8")
Notice = Callable[[str], Awaitable[bool]]


def _purpose(name: str) -> str:
    path = PurePosixPath(name)
    if path.name.startswith(".env"):
        return "环境配置，可能含敏感信息"
    if path.name.lower().startswith("readme"):
        return "仓库或目录说明"
    if path.name in {"pyproject.toml", "package.json", "requirements.txt", "pom.xml", "go.mod"}:
        return "项目或依赖配置"
    if path.name == ".gitignore":
        return "Git 忽略规则"
    if "tests" in path.parts or path.name.startswith("test_"):
        return "测试相关文件"
    if path.suffix in {".py", ".ts", ".js", ".java", ".go", ".rs", ".cpp", ".vue"}:
        return "程序源文件"
    if path.suffix in {".md", ".rst"}:
        return "文档"
    return "具体用途无法确定"


def _warning(directory, branch, sha, changes):
    labels = {"M": "修改", "A": "新增", "D": "删除", "T": "类型变化"}
    lines = []
    for path, code in changes.items():
        status = "未跟踪" if code == "??" else "、".join(
            prefix + labels[ch] for prefix, ch in zip(("已暂存", "未暂存"), code, strict=True) if ch != " "
        )
        lines.append(f"- {json.dumps(path, ensure_ascii=False)}（{status}，{_purpose(path)}）")
    return redact(
        f"基础工作区 {directory} 仅用于只读分析。以下文件按路径判断用途，修改请发起编码任务。\n"
        + "\n".join(lines)
        + f"\n复核通过后系统将自动丢弃上述本地改动、删除列出的未跟踪文件，"
        f"按远端 origin/{branch}（{sha}）重建基础工作区。任务工作区保持不变。\n",
    )


async def _run(sandbox, directory, url, configured, action, expected="", prefix=""):
    args = shlex.join([str(directory), url, configured, action, expected])
    command = f"{prefix}python3 -I - {args} <<'HARNESS_BASE'\n{_SCRIPT}\nHARNESS_BASE\n"
    result = await sandbox.run(command, timeout=timedelta(seconds=180), allow_replay=False)
    if result.exit_code:
        if action == "apply":
            raise ValueError("基础工作区重建失败，目标或文件可能已变化，请重新检查。")
        raise ValueError("无法核验基础工作区，请检查目标分支、权限、独有提交或异常文件。")
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or (action != "verify" and not {"branch", "sha"} <= data.keys()):
        raise ValueError("基础工作区核验结果不完整。")
    return data


@dataclass(frozen=True, slots=True)
class BaseVersion:
    configured: str
    branch: str
    sha: str
    revision: str
    offline: bool = False

    async def check(self, sandbox, directory, url):
        expected = json.dumps({"branch": self.branch, "sha": self.sha, "revision": self.revision})
        await _run(sandbox, directory, url, self.configured, "verify", expected)


async def sync_base(sandbox, directory, url, configured, *, require_existing, notify: Notice | None):
    prefix = repository_clone_command(directory, url, require_existing=require_existing)
    data = await _run(sandbox, directory, url, configured, "prepare", prefix=prefix)
    branch, sha = repository_base(f"{data['branch']}\n{data['sha']}", configured)
    if changes := data.get("changes"):
        message = _warning(directory, branch, sha, changes)
        if not notify or not await notify(message):
            raise ValueError("基础工作区变更说明未送达，未执行清理。")
        data = await _run(sandbox, directory, url, configured, "apply", data["fingerprint"])
        if data["branch"] != branch or data["sha"] != sha:
            raise ValueError("基础工作区重建后版本不符。")
    if not re.fullmatch("[0-9a-f]{32}", data.get("revision", "")):
        raise ValueError("基础工作区版本无效。")
    version = BaseVersion(configured, branch, sha, data["revision"], data.get("offline", False))
    if version.offline:
        message = redact(f"远端暂不可用，{directory} 仅使用本地旧版 origin/{branch}（{sha}）只读分析。\n")
        if not notify or not await notify(message):
            raise ValueError("无法告知本地旧版信息，已停止分析。")
        await version.check(sandbox, directory, url)
    return version
