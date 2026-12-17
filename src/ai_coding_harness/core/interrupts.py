"""Lifecycle and business kinds for durable user interrupts."""

from enum import StrEnum


class InterruptKind(StrEnum):
    GIT_APPROVAL = "git_approval"
    PLAN_CLOSE = "plan_close"
    SKILL_PUBLISH = "skill_publish"
    COMMAND_ENVIRONMENT = "command_environment"


class InterruptStatus(StrEnum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    RESUMING = "resuming"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class InterruptConflict(ValueError):
    """The interrupt has already moved on or belongs to a different execution."""


class InterruptNotFound(LookupError):
    """The interrupt does not exist in the requested session."""


class InterruptExpired(InterruptConflict):
    """The deadline for a user response has passed."""


class CredentialStorageUnavailable(RuntimeError):
    """Credential input could not be saved; the submission must roll back."""
