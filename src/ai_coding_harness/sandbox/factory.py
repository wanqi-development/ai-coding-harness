"""Build the Multi Worker OpenSandbox provider."""

from __future__ import annotations

from typing import Any

from ai_coding_harness.config import Settings
from ai_coding_harness.sandbox.provider import SandboxProvider


def build_sandbox_provider(settings: Settings, *, persistent_projects: bool = True) -> Any:
    return SandboxProvider(settings, persistent_projects=persistent_projects)
