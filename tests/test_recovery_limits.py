"""Recovery failures are bounded, durable and separate from operator authority."""

import asyncio
from pathlib import Path

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.agent.recovery import RecoveryAssessment
from collider_kvm.backends.mock import MockTarget
from collider_kvm.contracts import ActionProposal, AgentTask, KeyPress, Observation
from collider_kvm.control import ApprovalRequired, ControlError, TargetQuarantinedError
from collider_kvm.journal.models import (
    OwnershipError,
    PendingActionError,
    Resources,
    ResumeError,
)
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.durable import DurableExecutor
from tests.test_recovery import FixedAssessment, leave_pending, open_run


def test_source_frame_identity_cannot_be_reused_under_new_observation_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        observe = backend.observe

        async def repeated_source() -> Observation:
            frame = await observe()
            frame = frame.model_copy(
                update={
                    "capture": frame.capture.model_copy(
                        update={"source_frame_id": "same-native-source"}
                    )
                }
            )
            backend._observation = frame
            return frame

        monkeypatch.setattr(backend, "observe", repeated_source)
        assessor = FixedAssessment("unknown")
        with open_run(path, backend) as journal:
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=assessor,
                policy=RecoveryPolicy(max_attempts=3, base_backoff_seconds=0.0),
                model_bound=Resources(model_calls=1, model_tokens=7),
            )
            assert (
                result.disposition == "exhausted"
                and "source_frame_reused" in result.reason
            )
            assert assessor.calls == 1 and journal.state().usage.model_tokens == 7
            assert operator.ledger.state()[2] is not None
            assert target.received_keys == []

    asyncio.run(scenario())


def test_recovery_reservations_exhaust_the_original_model_budget(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        assessor = FixedAssessment("unknown")
        with open_run(path, backend) as journal:
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=assessor,
                policy=RecoveryPolicy(base_backoff_seconds=0.0),
                model_bound=Resources(model_calls=1, model_tokens=60),
            )
            assert (
                result.disposition == "exhausted"
                and result.reason == "run_budget_exhausted"
            )
            assert assessor.calls == 1 and journal.state().usage.model_tokens == 60
            elapsed = journal.state().usage.elapsed_seconds
        with open_run(path, backend) as journal:
            assert journal.state().usage.model_tokens == 60
            assert journal.state().usage.elapsed_seconds >= elapsed
            assert journal.recovery.read().attempts == 2  # type: ignore[union-attr]
        assert operator.ledger.state()[2] is not None and target.received_keys == []

    asyncio.run(scenario())


@pytest.mark.parametrize("freshness", ["unknown", "stale", "cache", "native_guard"])
def test_bad_freshness_or_unsettled_native_state_never_reaches_policy_or_clears_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    freshness: str,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        observe = backend.observe
        if freshness == "native_guard":

            async def guard(frame: Observation) -> bool:
                return False

            monkeypatch.setattr(backend, "_recovery_guard", guard)
        else:

            async def invalid_frame() -> Observation:
                frame = await observe()
                changes = (
                    {"provenance": "cache"}
                    if freshness == "cache"
                    else {"liveness": freshness}
                )
                frame = frame.model_copy(
                    update={"capture": frame.capture.model_copy(update=changes)}
                )
                backend._observation = frame
                return frame

            monkeypatch.setattr(backend, "observe", invalid_frame)
        policy = RecoveryPolicy(
            max_attempts=2, base_backoff_seconds=0.0, allow_observed_completion=True
        )
        assessor = FixedAssessment("satisfied")
        token = operator.ledger.state()[2]
        for _ in range(2):  # Reopening does not regain attempts or refresh credit.
            with open_run(path, backend) as journal:
                result = await DurableExecutor(
                    journal, backend, operator=operator
                ).reconcile(
                    assessor=assessor,
                    policy=policy,
                    model_bound=Resources(model_calls=1, model_tokens=7),
                )
                assert result.disposition == "exhausted"
                assert journal.recovery.read().attempts == 2  # type: ignore[union-attr]
                assert journal.state().usage.model_tokens == 0
                assert (
                    operator.ledger.state()[2] == token and target.received_keys == []
                )
                with pytest.raises(PendingActionError):
                    journal.ready()
        assert assessor.calls == 0

    asyncio.run(scenario())


def test_progress_stall_pauses_and_operator_confirmation_resolves_both_stores(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        with open_run(path, backend) as journal:
            original = journal.actions()[0]
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=FixedAssessment("unknown"),
                policy=RecoveryPolicy(
                    max_attempts=5, max_stalls=2, base_backoff_seconds=0.0
                ),
                model_bound=Resources(model_calls=1, model_tokens=7, cost_microusd=11),
            )
            assert (
                result.disposition == "operator_required"
                and result.reason == "progress_stalled"
            )
            assert result.review is not None
            state = journal.recovery.read()
            assert state is not None and (state.attempts, state.stalls) == (3, 2)
            assert journal.state().usage.model_tokens == 21
            assert operator.ledger.state()[2] is not None
            confirmed = await result.review.confirm(
                disposition="observed_completion",
                reason="trusted host inspected exact current fixture image; accept current state",
            )
            assert (
                confirmed.resolution is not None
                and confirmed.resolution.authority == "operator"
            )
            assert journal.actions()[0] == original and journal.unresolved() == ()
            assert operator.ledger.state()[2] is None and target.received_keys == []
            with pytest.raises(ControlError):
                await result.review.confirm(
                    disposition="safe_retry", reason="cannot reuse"
                )

    asyncio.run(scenario())


@pytest.mark.parametrize("invalidate", ["epoch", "frame", "owner"])
def test_operator_review_is_bound_to_its_original_epoch_image_and_owner(
    tmp_path: Path, invalidate: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(
            path, target, applied=True, risk="consequential"
        )
        journal = open_run(path, backend)
        try:
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=RecoveryPolicy(
                    base_backoff_seconds=0.0,
                    allow_observed_completion=True,
                    repeatable_operations=(KeyPress(key="ENTER"),),
                ),
                model_bound=Resources(),
            )
            assert (
                result.disposition == "operator_required" and result.review is not None
            )
            token = operator.ledger.state()[2]
            if invalidate == "epoch":
                operator.cancel()
                operator.resume()
            elif invalidate == "frame":
                await backend.observe()
            else:
                journal.close()
            if invalidate == "frame":
                rejected = await result.review.confirm(
                    disposition="observed_completion", reason="old view"
                )
                assert rejected.disposition == "operator_required"
            else:
                with pytest.raises((ControlError, OwnershipError)):
                    await result.review.confirm(
                        disposition="observed_completion", reason="old scope"
                    )
            assert operator.ledger.state()[2] == token and target.received_keys == [
                "ENTER"
            ]
        finally:
            journal.close()

    asyncio.run(scenario())


def test_consequential_action_requires_host_resolution_and_a_new_dispatch_approval(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(
            path, target, applied=True, risk="consequential"
        )
        with open_run(path, backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            result = await executor.reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=RecoveryPolicy(
                    allow_observed_completion=True, base_backoff_seconds=0.0
                ),
                model_bound=Resources(),
            )
            assert (
                result.review is not None and result.disposition == "operator_required"
            )
            await result.review.confirm(
                disposition="safe_retry",
                reason="operator explicitly permits a NEW plan; this does not approve its input",
            )

            class ConsequentialModel(MockModel):
                async def propose(
                    self, *, task: AgentTask, observation: Observation
                ) -> ActionProposal:
                    return ActionProposal(
                        operation=KeyPress(key="ENTER"), risk="consequential"
                    )

            with pytest.raises(ApprovalRequired) as request:
                await executor.step(
                    model=ConsequentialModel(),
                    action_id="new-plan",
                    model_bound=Resources(),
                )
            assert request.value.prepared is not None
            request.value.prepared.close()
            assert target.received_keys == ["ENTER"]
            ack = journal.actions()[0].acknowledgement
            assert ack is not None and ack.status == "uncertain"

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", ["target", "generation", "policy", "scope"])
def test_conflicting_identity_generation_or_recovery_policy_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        policy = RecoveryPolicy(max_attempts=2, base_backoff_seconds=0.0)
        with open_run(path, backend) as journal:
            if invalid in {"policy", "scope"}:
                journal.recovery.configure(policy, operator.recovery_scope())
                if invalid == "policy":
                    policy = policy.model_copy(update={"max_attempts": 3})
                else:
                    operator.set_phase(
                        phase="changed", resource="other resource", nondestructive=True
                    )
            elif invalid == "generation":

                async def noop(*, refresh_auth: bool = False) -> None:
                    pass

                monkeypatch.setattr(backend, "_reconnect", noop)
            else:
                status = backend.status

                async def wrong_target():  # type: ignore[no-untyped-def]
                    return (await status()).model_copy(
                        update={"target_id": "different-target"}
                    )

                monkeypatch.setattr(backend, "status", wrong_target)
            with pytest.raises(ResumeError):
                await DurableExecutor(journal, backend, operator=operator).reconcile(
                    assessor=FixedAssessment("satisfied"),
                    policy=policy,
                    model_bound=Resources(),
                )
            assert operator.ledger.state()[2] is not None and target.received_keys == []

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["pause", "cancel", "takeover"])
def test_control_stop_during_reconciliation_retains_attempt_reservation_and_quarantine(
    tmp_path: Path, stop: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        entered = asyncio.Event()

        class Waiting(FixedAssessment):
            async def assess(
                self, *, task: AgentTask, observation: Observation
            ) -> RecoveryAssessment:
                entered.set()
                await asyncio.Event().wait()
                return await super().assess(task=task, observation=observation)

        with open_run(path, backend) as journal:
            pending = asyncio.create_task(
                DurableExecutor(journal, backend, operator=operator).reconcile(
                    assessor=Waiting("unknown"),
                    policy=RecoveryPolicy(base_backoff_seconds=0.0),
                    model_bound=Resources(model_calls=1, model_tokens=7),
                )
            )
            await asyncio.wait_for(entered.wait(), 1)
            getattr(operator, stop)()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 1)
            assert journal.state().usage.model_tokens == 7
            state = journal.recovery.read()
            assert (
                state is not None
                and state.attempts == 1
                and state.phase == "attempting"
            )
            assert target.received_keys == []
            with pytest.raises(TargetQuarantinedError):
                operator.ledger.ready()

    asyncio.run(scenario())
