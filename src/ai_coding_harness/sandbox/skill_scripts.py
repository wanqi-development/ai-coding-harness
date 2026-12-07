"""Execute packaged scripts in disposable sandboxes without session credentials or mounts."""

from __future__ import annotations

import json
import logging
import shlex
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import PurePosixPath
from uuid import uuid4

from opensandbox.exceptions import SandboxException
from opensandbox.models.sandboxes import NetworkPolicy

from ai_coding_harness.config import Settings
from ai_coding_harness.core.skill_spec import SkillDraft, SkillSpecError, valid_package_path
from ai_coding_harness.sandbox.factory import build_sandbox_provider
from ai_coding_harness.sandbox.skill_packages import write_package

_LANGUAGES = {
    ".py": "python3",
    ".sh": "bash",
    ".bash": "bash",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
}
ScriptRunner = Callable[
    [SkillDraft, str, list[str], dict[str, str], list[str]],
    Awaitable[dict],
]
logger = logging.getLogger(__name__)

_EXECUTE = """import hashlib, json, os, subprocess, sys, tempfile
from pathlib import Path
root, argv, outputs = json.loads(sys.argv[1])
root = Path(root)
with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
    try:
        completed = subprocess.run(
            argv, cwd=root, stdout=stdout, stderr=stderr, stdin=subprocess.DEVNULL,
            timeout=20, env={"PATH": os.defpath + ":/usr/local/bin", "LANG": "C.UTF-8"},
        )
        code = completed.returncode
    except subprocess.TimeoutExpired:
        code = 124
    stdout.seek(0)
    stderr.seek(0)
    result = {
        "exit_code": code,
        "stdout": stdout.read(8192).decode("utf-8", "replace"),
        "stderr": stderr.read(8192).decode("utf-8", "replace"),
        "outputs": {},
    }
for name in outputs:
    path = root / name
    if path.resolve() != path or not path.is_file():
        result["outputs"][name] = {"error": "文件不存在或不是普通文件"}
        continue
    with path.open("rb") as source:
        data = source.read(65537)
    if len(data) > 65536:
        result["outputs"][name] = {"error": "产物超过 64 KiB"}
        continue
    result["outputs"][name] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    if b"\\x00" not in data:
        result["outputs"][name]["text"] = data[:2048].decode("utf-8", "replace")
print(json.dumps(result, ensure_ascii=True))
"""


def can_run_script(draft: SkillDraft, path: str) -> bool:
    file = draft.files.get(path)
    return file is not None and (
        file.executable or PurePosixPath(path).suffix.lower() in _LANGUAGES
    )


def build_script_runner(settings: Settings) -> ScriptRunner:
    async def run(
        draft: SkillDraft,
        path: str,
        args: list[str],
        inputs: dict[str, str],
        outputs: list[str],
    ) -> dict:
        if not can_run_script(draft, path):
            raise SkillSpecError(f"Skill 包没有可执行的文件：{path}")
        if len(args) > 32 or any("\0" in arg or len(arg) > 2048 for arg in args):
            raise SkillSpecError("脚本参数超限或无效")
        if any(not valid_package_path(name) for name in [*inputs, *outputs]):
            raise SkillSpecError("输入和产物必须使用合法的相对路径")
        if len(inputs) > 16 or sum(len(text.encode("utf-8")) for text in inputs.values()) > 65536:
            raise SkillSpecError("脚本输入文件超限")
        if len(outputs) > 8:
            raise SkillSpecError("最多读取 8 个脚本产物")
        if any(
            name in {"SKILL.md", *draft.files}
            or any(
                file.startswith(name + "/") or name.startswith(file + "/") for file in draft.files
            )
            for name in inputs
        ):
            raise SkillSpecError("脚本输入不能覆盖 Skill 包内文件")
        isolated_settings = settings.model_copy(
            update={
                "wsl_allow_network": False,
                "sandbox_timeout_minutes": min(settings.sandbox_timeout_minutes, 5),
            }
        )
        provider = build_sandbox_provider(isolated_settings, persistent_projects=False)
        options = {}
        if settings.effective_sandbox_provider == "opensandbox":
            options = {"initialize": False, "network_policy": NetworkPolicy(default_action="deny")}
        try:
            sandbox = await provider.create(session_id=f"skill-script-{uuid4().hex}", **options)
        except (SandboxException, OSError, RuntimeError) as exc:
            logger.warning("无法创建 Skill 脚本沙箱：%s", type(exc).__name__)
            raise SkillSpecError("无法启动隔离的 Skill 脚本沙箱") from exc
        try:
            root = "/ai_coding/tmp/skill-package"
            prepared = await sandbox.run(f"mkdir -p -- {root}", timeout=timedelta(seconds=10))
            if not prepared.ok:
                raise SkillSpecError("无法创建隔离的 Skill 脚本工作目录")
            await write_package(sandbox, root, draft)
            for name, content in inputs.items():
                await sandbox.write_file(f"{root}/{name}", content.encode("utf-8"), mode=0o644)
            executable = f"./{path}"
            interpreter = _LANGUAGES.get(PurePosixPath(path).suffix.lower())
            argv = ([interpreter] if interpreter else []) + [executable, *args]
            command = shlex.join(
                [
                    "python3",
                    "-I",
                    "-c",
                    _EXECUTE,
                    json.dumps([root, argv, outputs]),
                ]
            )
            result = await sandbox.run(command, timeout=timedelta(seconds=30))
            if not result.ok:
                raise SkillSpecError("无法执行脚本或读取脚本结果，请核对沙箱和运行时")
            return json.loads(result.stdout.replace("\r", "").replace("\n", ""))
        except (SandboxException, OSError) as exc:
            raise SkillSpecError("Skill 脚本沙箱读写失败，可重新试跑") from exc
        finally:
            try:
                await provider.destroy(sandbox)
            except Exception:
                logger.exception("清理 Skill 脚本沙箱失败")

    return run
