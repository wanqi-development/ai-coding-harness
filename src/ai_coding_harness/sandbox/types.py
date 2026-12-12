"""Sandbox values shared by both runtimes."""

from dataclasses import dataclass


@dataclass
class CommandResult:
    """Normalized result of a sandbox command execution."""

    exit_code: int | None
    stdout: str
    stderr: str
    text: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0
