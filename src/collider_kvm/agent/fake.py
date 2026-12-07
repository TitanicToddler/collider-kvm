"""Offline scripted provider; it makes no vision/model compatibility claim."""

import hashlib
from typing import Literal

from collider_kvm.agent.planning import Decision, ProgressContext, ProviderReply
from collider_kvm.agent.recovery import RecoveryAssessment
from collider_kvm.contracts import AgentTask, Observation
from collider_kvm.journal.models import Resources


class ScriptedProvider:
    def __init__(self, decisions: tuple[Decision, ...]) -> None:
        self.decisions = tuple(Decision.model_validate(d) for d in decisions)
        self.fingerprint = (
            "offline-script:"
            + hashlib.sha256(
                "".join(d.model_dump_json() for d in self.decisions).encode()
            ).hexdigest()
        )
        self.bound = Resources()
        self.timeout_seconds = 5.0

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply:
        if mode == "recover":
            text = RecoveryAssessment(
                postcondition="unknown",
                progress_key="offline-unknown",
                reason="offline script cannot infer interrupted effects",
            ).model_dump_json()
        else:
            index = progress.actions_recorded
            decision = (
                self.decisions[index]
                if index < len(self.decisions)
                else Decision(
                    kind="complete",
                    proposal=None,
                    reason="offline script ended; unverified",
                )
            )
            text = decision.model_dump_json()
        return ProviderReply(text=text, usage=Resources())
