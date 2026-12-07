"""Bounded public image planning records; completion is a model claim only."""

import json
from dataclasses import dataclass
from typing import Any, Literal, Protocol, Self

from pydantic import Field, model_validator

from collider_kvm.contracts import ActionProposal, AgentTask, Observation
from collider_kvm.contracts.actions import Operation
from collider_kvm.contracts.base import ContractModel
from collider_kvm.journal.models import Resources


def json_object(raw: bytes | str, *, limit: int = 65_536) -> dict[str, Any]:
    if len(raw) > limit:
        raise ValueError("JSON message exceeds the limit")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def constant(value: str) -> None:
        raise ValueError("non-finite JSON number")

    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


class PublicStep(ContractModel):
    operation: Operation
    acknowledgement: Literal["accepted", "applied", "rejected", "uncertain", "missing"]


class ProgressContext(ContractModel):
    recent: tuple[PublicStep, ...] = Field(default=(), max_length=4)
    actions_recorded: int = Field(default=0, ge=0)


class Decision(ContractModel):
    kind: Literal["action", "complete"]
    proposal: ActionProposal | None
    reason: str = Field(min_length=1, max_length=1024)

    @model_validator(mode="after")
    def matching_kind(self) -> Self:
        if (self.kind == "action") != (self.proposal is not None):
            raise ValueError("action requires a proposal; completion forbids it")
        return self


@dataclass(frozen=True)
class ProviderReply:
    text: str
    usage: Resources | None


class VisionProvider(Protocol):
    fingerprint: str
    bound: Resources
    timeout_seconds: float

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply: ...


class ModelComplete(Exception):
    """No input intent was issued; this is not independent success."""


class ProviderFailure(Exception):
    def __init__(self, code: str, *, usage: Resources | None = None) -> None:
        self.code, self.usage = code, usage
        super().__init__(code)
