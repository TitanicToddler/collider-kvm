"""Integrated recovery policy/ledger tests; verified mock metadata is test-only."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.agent.recovery import RecoveryAssessment
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionProposal,
    AgentTask,
    CaptureMetadata,
    KeyPress,
    Observation,
)
from collider_kvm.control import OperatorContext
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.durable import DurableExecutor
from tests.journal_helpers import journal_task
from tests.runtime_helpers import fixture_operator


class VerifiedTestBackend(MockBackend):
    """Synthetic test attestation, never a claim that the ordinary mock is live."""

    async def observe(self) -> Observation:
        frame = await super().observe()
        now = datetime.now(UTC)
        frame = frame.model_copy(
            update={
                "received_at": now,
                "capture": CaptureMetadata(
                    provenance="mock",
                    clock="host",
                    captured_at=now,
                    source_frame_id=frame.observation_id,
                    liveness="verified",
                    liveness_evidence="test-only synthetic live attestation",
                ),
            }
        )
        self._observation = frame
        return frame


class FixedAssessment:
    def __init__(
        self, postcondition: Literal["satisfied", "not_satisfied", "unknown"]
    ) -> None:
        self.postcondition = postcondition
        self.calls = 0

    async def assess(
        self, *, task: AgentTask, observation: Observation
    ) -> RecoveryAssessment:
        self.calls += 1
        assert observation.image_png and not hasattr(task, "success_oracle_ref")
        return RecoveryAssessment(
            postcondition=self.postcondition,
            progress_key="same-visible-state",
            reason="offline fake image assessment",
        )


def open_run(path: Path, backend: MockBackend) -> Journal:
    return Journal(
        path,
        run_id="recovery-test",
        target_id=backend._target_id,
        task_version="1",
        task=journal_task(max_actions=10, max_model_calls=20),
    )


async def leave_pending(
    path: Path,
    target: MockTarget,
    *,
    applied: bool,
    risk: Literal["low", "consequential"] = "low",
) -> tuple[VerifiedTestBackend, OperatorContext]:
    class LostAck(VerifiedTestBackend):
        async def send(self, action: Action) -> Acknowledgement:
            if applied:
                await super().send(action)
            raise ConnectionError("synthetic lost reply")

    backend = LostAck(target)
    operator = fixture_operator(target.target_id)

    class InitialModel(MockModel):
        async def propose(
            self, *, task: AgentTask, observation: Observation
        ) -> ActionProposal:
            proposal = await super().propose(task=task, observation=observation)
            return proposal.model_copy(update={"risk": risk})

    with open_run(path, backend) as journal:
        with await DurableExecutor(journal, backend, operator=operator).prepare_step(
            model=InitialModel(), action_id="original", model_bound=Resources()
        ) as prepared:
            if risk == "consequential":
                operator.approve(prepared.action, geometry=prepared.before.geometry)
            result = await prepared.continue_step()
        assert result.acknowledgement.status == "uncertain"
    # The same target identity/lifetime survives; a healthy transport wrapper is
    # independent from the image-only assessor and preserves its quarantine.
    healthy = VerifiedTestBackend(target)
    healthy._generation = backend._generation
    return healthy, operator


@pytest.mark.parametrize("applied", [False, True])
def test_integrated_reconciliation_preserves_ack_and_continues_without_blind_replay(
    tmp_path: Path, applied: bool
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=applied)
        assessor = FixedAssessment("satisfied" if applied else "not_satisfied")
        with open_run(path, backend) as journal:
            original = journal.actions()[0]
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).recover_and_continue(
                assessor=assessor,
                policy=RecoveryPolicy(
                    base_backoff_seconds=0.0,
                    allow_observed_completion=True,
                    repeatable_operations=(KeyPress(key="ENTER"),),
                ),
                model_bound=Resources(),
                retry_model=MockModel(),
                retry_bound=Resources(),
            )
            assert result.disposition == (
                "observed_completion" if applied else "safe_retry"
            )
            assert (result.retry is not None) is (not applied)
            assert target.received_keys == ["ENTER"]
            assert journal.actions()[0] == original
            assert journal.pending() == (original,) and journal.unresolved() == ()
            assert operator.ledger.state()[2] is None
            journal.ready()
        with open_run(path, backend) as reopened:
            assert reopened.unresolved() == ()
            assert reopened.actions()[0] == original

    asyncio.run(scenario())
