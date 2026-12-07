"""A fixed-response model for repeatable wiring tests without credentials."""

from dataclasses import dataclass

from collider_kvm.contracts import ActionProposal, AgentTask, KeyPress, Observation


@dataclass(frozen=True)
class MockModel:
    """Return one configured key; this mock does not interpret the image."""

    key: str = "ENTER"

    async def propose(
        self, *, task: AgentTask, observation: Observation
    ) -> ActionProposal:
        return ActionProposal(operation=KeyPress(key=self.key), risk="low")
