from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.core.skill_spec import SkillRole
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials

NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"

VariableName = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]


class InterruptChoice(BaseModel, extra="forbid"):
    choice: str = Field(min_length=1)


class CredentialSubmission(BaseModel, extra="forbid"):
    mode: Literal["task", "command"]
    values: dict[str, SecretStr] = Field(max_length=32)

    @field_validator("values")
    @classmethod
    def validate_values(cls, values: dict[str, SecretStr]) -> dict[str, SecretStr]:
        for value in values.values():
            if not 1 <= len(value.get_secret_value()) <= 8192:
                raise ValueError("Invalid environment value length")
            EnvironmentValue.valid_process_value(value)
        return values


class EnvironmentValue(BaseModel):
    value: SecretStr = Field(min_length=1, max_length=8192)
    description: str = Field(default="", max_length=500)

    @field_validator("value")
    @classmethod
    def valid_process_value(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if "\x00" in raw:
            raise ValueError("Invalid process environment value")
        try:
            raw.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Invalid process environment value") from None
        return value


class InitialEnvironmentVariable(EnvironmentValue):
    name: VariableName


class EnvironmentItem(BaseModel):
    name: str
    description: str
    updated_at: datetime

    model_config = {"from_attributes": True}


@dataclass(frozen=True)
class SubmissionContext:
    db: AsyncSession
    user_id: int | None
    credentials: TemporaryCredentials | None = None


@dataclass(frozen=True)
class InterruptDecision:
    decision: str
    response: dict[str, Any]
    # Request-local hook only; never serialize the callable or the submitted secrets.
    on_accepted: Callable[[], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False
    )


class SkillPublishResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roles: list[SkillRole]


InterruptSubmission = InterruptChoice | CredentialSubmission
