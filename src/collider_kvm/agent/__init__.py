"""Model policy seam; live providers and the bounded agent loop are deferred."""

from typing import Protocol

from collider_kvm.contracts import ActionProposal, AgentTask, Observation


class Model(Protocol):
    """Accept public task/observation records, never evaluator configuration.

    The policy proposes an operation. Only the runtime binds dispatch identities
    and the observation/connection reference; a policy cannot select those fields.
    """

    async def propose(
        self, *, task: AgentTask, observation: Observation
    ) -> ActionProposal: ...
