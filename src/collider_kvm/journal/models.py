"""Private durable records; never add these to planner/tool arguments."""

import json
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from collider_kvm.contracts import Action, AgentTask
from collider_kvm.contracts.base import ContractModel, NonEmptyStr

Count = Annotated[int, Field(ge=0, le=2**63 - 1)]


class JournalRecord(ContractModel):
    record_version: Literal[1] = 1

    @field_validator("record_version", mode="before")
    @classmethod
    def strict_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("unsupported journal record version")
        return value


class AgentPauseBinding(JournalRecord):
    """Private attribution of a stop, never input/approval authority."""

    run_id: NonEmptyStr
    target_id: NonEmptyStr
    journal: NonEmptyStr
    binding: NonEmptyStr
    marker: str | None
    action: Action | None
    claim_epoch: Count | None

    @model_validator(mode="after")
    def intent_pair(self) -> Self:
        if (self.marker is None) != (self.action is None):
            raise ValueError("pause marker and intent must be paired")
        return self


class Resources(JournalRecord):
    """Conservative provider charge; currency is integer micro-US dollars."""

    model_calls: Count = 0
    model_tokens: Count = 0
    cost_microusd: Count = 0

    @model_validator(mode="after")
    def nonzero_resources_require_call(self) -> Self:
        if self.model_calls == 0 and (self.model_tokens or self.cost_microusd):
            raise ValueError("nonzero provider resources require a model call")
        return self


class Usage(Resources):
    actions: Count = 0
    elapsed_seconds: float = Field(default=0.0, ge=0)


class Checkpoint(JournalRecord):
    phase: Literal["ready", "intent", "uncertain", "acknowledged"] = "ready"
    last_action_id: NonEmptyStr | None = None
    observation_id: NonEmptyStr | None = None
    progress_json: str = Field(default="{}", max_length=65_536)

    @field_validator("progress_json")
    @classmethod
    def structured_progress(cls, value: str) -> str:
        def invalid_constant(constant: str) -> None:
            raise ValueError(f"non-finite JSON constant: {constant}")

        parsed = json.loads(value, parse_constant=invalid_constant)
        if not isinstance(parsed, dict):
            raise ValueError("checkpoint progress must be a JSON object")
        return json.dumps(
            parsed, sort_keys=True, separators=(",", ":"), allow_nan=False
        )


class RunState(JournalRecord):
    run_id: NonEmptyStr
    target_id: NonEmptyStr
    task_version: NonEmptyStr
    task: AgentTask
    retain_images: bool
    created_wall: float = Field(ge=0)
    last_wall: float = Field(ge=0)
    revision: Count = 0
    usage: Usage = Usage()
    checkpoint: Checkpoint = Checkpoint()

    @model_validator(mode="after")
    def consistent_time(self) -> Self:
        if (
            self.last_wall < self.created_wall
            or self.usage.elapsed_seconds > self.last_wall - self.created_wall
        ):
            raise ValueError("inconsistent durable run time")
        return self


class JournalError(RuntimeError):
    """Fail closed; callers must not infer anything about external effects."""


class OwnershipError(JournalError):
    pass


class ResumeError(JournalError):
    pass


class BudgetExceeded(JournalError):
    pass


class PendingActionError(JournalError):
    pass


class ArtifactUnavailable(JournalError):
    def __init__(self, reason: Literal["omitted", "missing", "invalid"]) -> None:
        self.reason = reason
        super().__init__(f"observation artifact {reason}; no image reconstructed")
