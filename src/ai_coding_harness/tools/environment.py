"""Read-only inventory of commands available in the target execution sandbox."""

from __future__ import annotations

import json
import re
import shlex
from datetime import UTC, datetime

from deepagents.backends.protocol import BackendProtocol
from langchain_core.tools import BaseTool, tool
from pydantic import Field

from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.tools.repository_args import RepositoryArgs

_COMMANDS = (
    "git", "python", "python3", "pytest", "uv", "poetry", "pip", "pip3",
    "java", "javac", "mvn", "gradle", "node", "npm", "pnpm", "yarn", "bun",
    "go", "cargo", "rustc", "make", "cmake", "gcc", "clang", "dotnet",
    "mysql", "mysqladmin", "mysqld", "psql", "pg_isready", "redis-cli", "sqlite3",
    "docker", "podman", "apt-get", "apk", "dnf", "yum", "brew",
)
_SAFE_COMMAND_NAME = re.compile(r"[A-Za-z0-9_.+-]{1,80}")


def _probe_command(repo_dir: str, commands: list[str]) -> str:
    names = " ".join(shlex.quote(name) for name in commands)
    versioned_names = " ".join(shlex.quote(name) for name in _COMMANDS)
    return f"""set +e
if cd {shlex.quote(repo_dir)} 2>/dev/null; then
  printf 'repository\\tcheckout\\tavailable\\n'
else
  printf 'repository\\tcheckout\\tunavailable\\n'
fi
find_command() {{
  candidate=$(command -v "$1" 2>/dev/null)
  case "$candidate" in /*) printf '%s' "$candidate" ;; *) printf '' ;; esac
}}
for name in {names}; do
  path=$(find_command "$name")
  if [ -z "$path" ]; then
    printf 'command\\t%s\\tmissing\\t\\n' "$name"
    continue
  fi
  case " {versioned_names} " in
    *" $name "*)
      case "$name" in
        java|javac) version=$("$path" -version 2>&1) ;;
        *) version=$("$path" --version 2>&1) ;;
      esac
      ;;
    *) version="not checked" ;;
  esac
  version=$(printf '%s' "$version" | tr '\\t\\r\\n' '   ')
  printf 'command\\t%s\\tavailable\\t%s\\t%s\\n' "$name" "$path" "$version"
done
for wrapper in mvnw gradlew; do
  if [ -x "./$wrapper" ]; then
    printf 'wrapper\\t%s\\tavailable\\t./%s\\n' "$wrapper" "$wrapper"
  else
    printf 'wrapper\\t%s\\tmissing\\t\\n' "$wrapper"
  fi
done
probe='import socket; s=socket.socket(); s.settimeout(1); print("available" if s.connect_ex(("127.0.0.1",3306)) == 0 else "unavailable"); s.close()'
python_path=$(find_command python3)
if [ -n "$python_path" ]; then
  service=$("$python_path" -c "$probe" 2>/dev/null)
else
  python_path=$(find_command python)
  if [ -n "$python_path" ]; then
    service=$("$python_path" -c "$probe" 2>/dev/null)
  else
    service=unknown
  fi
fi
printf 'service\\tmysql_localhost_3306\\t%s\\n' "${{service:-unknown}}"
"""


class EnvironmentArgs(RepositoryArgs):
    commands: list[str] | None = Field(None, description="需要检查的命令名称列表。")


def build_environment_tools(
    backend: BackendProtocol, repo_dir: str, *, dynamic: bool = False, qa_read_only: bool = False,
    session_id: int | None = None, user_id: int | None = None,
) -> list[BaseTool]:
    """Expose a bounded, read-only capability probe to planning and coding agents."""

    @tool(args_schema=EnvironmentArgs)
    async def getExecutionEnvironment(commands: list[str] | None = None, session_repo_id: int | None = None) -> str:
        """检查当前项目沙箱的常见工具和指定命令，并探测本地 MySQL 默认端口。"""
        additional = commands or []
        if len(additional) > 20 or any(
            not _SAFE_COMMAND_NAME.fullmatch(name) for name in additional
        ):
            return "命令列表无效。最多查询 20 个额外命令名，且只能包含字母、数字、点、下划线、加号或连字符。"
        requested = list(dict.fromkeys([*_COMMANDS, *additional]))

        active_backend = backend
        active_dir = repo_dir
        if dynamic:
            turn = current_turn()
            if (not isinstance(turn, TurnContext) or turn.session.db_id <= 0
                    or (session_id is not None and turn.session.db_id != session_id)
                    or (user_id is not None and turn.session.user_id != user_id)):
                return "未定位目标仓库，无法查询项目环境。"
            if qa_read_only:
                default_backend = getattr(turn.runtime.backend, "default", None)
                if default_backend is None:
                    return "QA 当前会话只读工作区不可用。"
                active_backend = default_backend
                active_dir = turn.task.repo_dir if turn.task else repo_dir
            elif turn.task is not None:
                active_backend = turn.runtime.backend
                active_dir = turn.task.repo_dir
            else:
                return "未定位目标仓库，无法查询项目环境。"

        try:
            result = await active_backend.aexecute(_probe_command(active_dir, requested), timeout=20)
        except Exception as exc:  # noqa: BLE001 - probe failure is returned as diagnostic data
            return json.dumps({
                "checked_at": datetime.now(UTC).isoformat(),
                "scope": "target project execution sandbox",
                "probe_error": type(exc).__name__,
            }, ensure_ascii=False)
        if result.exit_code != 0:
            return json.dumps({
                "checked_at": datetime.now(UTC).isoformat(),
                "scope": "target project execution sandbox",
                "probe_error": result.output[:1000],
            }, ensure_ascii=False)

        commands: list[dict[str, str | bool]] = []
        wrappers: list[dict[str, str | bool]] = []
        services: list[dict[str, str]] = []
        repository: dict[str, str] = {}
        for line in result.output.splitlines():
            fields = line.split("\t")
            if fields[0] == "repository" and len(fields) >= 3:
                repository[fields[1]] = fields[2]
            elif fields[0] == "command" and len(fields) >= 4:
                commands.append({
                    "name": fields[1],
                    "available": fields[2] == "available",
                    "path": fields[3] if fields[2] == "available" else "",
                    "version": fields[4] if len(fields) > 4 else "",
                })
            elif fields[0] == "wrapper" and len(fields) >= 3:
                wrappers.append({
                    "name": fields[1],
                    "available": fields[2] == "available",
                    "path": fields[3] if len(fields) > 3 else "",
                })
            elif fields[0] == "service" and len(fields) >= 3:
                services.append({"name": fields[1], "status": fields[2]})

        return json.dumps({
            "checked_at": datetime.now(UTC).isoformat(),
            "scope": "target project execution sandbox",
            "repository": repository,
            "commands": commands,
            "project_wrappers": wrappers,
            "services": services,
            "service_probe_scope": "TCP 127.0.0.1:3306 only",
        }, ensure_ascii=False)

    return [getExecutionEnvironment]
