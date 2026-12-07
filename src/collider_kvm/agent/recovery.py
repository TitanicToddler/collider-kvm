"""Image-only recovery assessment; statements here convey no host authority."""

from typing import Literal, Protocol

from pydantic import Field

from collider_kvm.contracts import AgentTask, Observation
from collider_kvm.contracts.base import ContractModel


class RecoveryAssessment(ContractModel):
    postcondition: Literal["satisfied", "not_satisfied", "unknown"]
    progress_key: str = Field(min_length=1, max_length=256)
    reason: str = Field(min_length=1, max_length=2048)


class RecoveryAssessor(Protocol):
    async def assess(
        self, *, task: AgentTask, observation: Observation
    ) -> RecoveryAssessment: ...
