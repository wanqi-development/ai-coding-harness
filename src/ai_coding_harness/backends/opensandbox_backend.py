"""OpenSandbox-backed implementation of deepagents' ``SandboxBackendProtocol``.

Subclasses :class:`~deepagents.backends.sandbox.BaseSandbox`, which derives
``ls``/``read``/``write``/``edit``/``grep``/``glob`` from ``execute()`` plus
``upload_files()``/``download_files()``. The OpenSandbox SDK is async-only, so
this backend implements the async primitives and leaves the sync ones
unimplemented — the agent runs under asyncio and only exercises the async path.
"""

from __future__ import annotations

import posixpath
import shlex
from datetime import timedelta
from typing import Any

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from ai_coding_harness.safety.command_redaction import redact_command_text, redact_command_values
from ai_coding_harness.safety.git_policy import git_actions
from ai_coding_harness.safety.permissions import CommandSafety
from ai_coding_harness.sandbox.proxy import CommandOutcomeUnknown, OpenSandboxProxy
from ai_coding_harness.sandbox.types import CommandResult


def _combined_output(result: CommandResult) -> str:
    return "\n".join(part for part in (result.stdout, result.stderr) if part)


class OpenSandboxBackend(BaseSandbox):
    """File + shell backend that delegates to an OpenSandbox sandbox."""

    def __init__(
        self,
        sandbox: Any,
        safety: CommandSafety | None = None,
        *,
        cwd: str | None = None,
    ) -> None:
        self._sandbox = sandbox
        self._safety = safety
        self._cwd = cwd

    @property
    def id(self) -> str:
        return self._sandbox.id

    # -- async primitives (used by the agent under asyncio) ---------------

    async def aexecute(
        self,
        command: str,
        *,
        timeout: int | None = None,
        envs: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> ExecuteResponse:
        if self._safety is not None:
            reason = self._safety.check(command)
            if reason is not None:
                return ExecuteResponse(output=reason, exit_code=1)
        from ai_coding_harness.agent.turn_context import directory_for_sandbox

        bound_dir = directory_for_sandbox(self._sandbox)
        if cwd is None:
            cwd = bound_dir or self._cwd
        options: dict[str, Any] = {"timeout": timedelta(seconds=timeout) if timeout is not None else None}
        if cwd is not None:
            options["cwd"] = cwd
        if not envs:
            if isinstance(self._sandbox, OpenSandboxProxy) and (bound_dir or git_actions(command) & {"commit", "push"}):
                options["allow_replay"] = False
            result = await self._sandbox.run(command, **options)
            return ExecuteResponse(output=_combined_output(result), exit_code=result.exit_code)

        with redact_command_values(envs.values()):
            if isinstance(self._sandbox, OpenSandboxProxy):
                options["allow_replay"] = False
            try:
                result = await self._sandbox.run(command, envs=envs, **options)
            except (TimeoutError, CommandOutcomeUnknown):
                raise CommandOutcomeUnknown("命令可能已执行，结果未知，请核验现场，禁止自动重试。") from None
            except Exception as exc:  # noqa: BLE001 - redact SDK exceptions
                # Keep the SDK exception and request out of the tool/graph state.
                error = redact_command_text(f"沙箱命令执行失败（{type(exc).__name__}）：{exc}")
            else:
                return ExecuteResponse(
                    output=redact_command_text(_combined_output(result)), exit_code=result.exit_code,
                )
            raise RuntimeError(error) from None

    async def aupload_files(
        self,
        files: list[tuple[str, bytes]],
    ) -> list[FileUploadResponse]:
        parents = {
            posixpath.dirname(path)
            for path, _ in files
            if posixpath.dirname(path) not in ("", "/")
        }
        if parents:
            directories = " ".join(shlex.quote(parent) for parent in sorted(parents))
            await self._sandbox.run(f"mkdir -p -- {directories}")

        responses: list[FileUploadResponse] = []
        for path, content in files:
            try:
                await self._sandbox.write_file(path, content)
                responses.append(FileUploadResponse(path=path, error=None))
            except Exception as exc:  # noqa: BLE001  # partial success per file
                responses.append(FileUploadResponse(path=path, error=str(exc)))
        return responses

    async def adownload_files(
        self,
        paths: list[str],
    ) -> list[FileDownloadResponse]:
        responses: list[FileDownloadResponse] = []
        for path in paths:
            try:
                text = await self._sandbox.read_file(path)
                responses.append(
                    FileDownloadResponse(
                        path=path,
                        content=text.encode("utf-8"),
                        error=None,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                responses.append(
                    FileDownloadResponse(path=path, content=None, error=str(exc))
                )
        return responses

    # -- sync primitives (unused in the async app; present for ABC) -------

    def execute(
        self,
        command: str,
        *,
        timeout: int | None = None,
    ) -> ExecuteResponse:
        raise NotImplementedError("OpenSandboxBackend is async-only; use aexecute")

    def upload_files(
        self,
        files: list[tuple[str, bytes]],
    ) -> list[FileUploadResponse]:
        raise NotImplementedError(
            "OpenSandboxBackend is async-only; use aupload_files"
        )

    def download_files(
        self,
        paths: list[str],
    ) -> list[FileDownloadResponse]:
        raise NotImplementedError(
            "OpenSandboxBackend is async-only; use adownload_files"
        )
