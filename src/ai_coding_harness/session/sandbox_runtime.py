"""Resources shared by all turns in one session."""

from dataclasses import dataclass

from deepagents.backends import BackendProtocol

from ai_coding_harness.sandbox.proxy import OpenSandboxProxy


@dataclass(slots=True)
class SandboxRuntime:
    """Only the sandbox, its default backend and the version installed in the sandbox."""

    sandbox: OpenSandboxProxy
    backend: BackendProtocol
    credential_version: int = 0
