"""Parent R1/R3/R4 and I1/I2/I4/I5: fail at supported persistence boundaries."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.agent.recovery import RecoveryAssessment
from collider_kvm.backends.mock import MockTarget
from collider_kvm.contracts import AgentTask, Observation
from collider_kvm.control import ControlError
from collider_kvm.journal.models import PendingActionError, Resources, ResumeError
from collider_kvm.journal.recovery import RecoveryPolicy, RecoveryStore
from collider_kvm.runtime.durable import DurableExecutor
from tests.runtime_helpers import fixture_operator
from tests.test_recovery import (
    FixedAssessment,
    VerifiedTestBackend,
    leave_pending,
    open_run,
)
from tests.test_recovery_persistence import v1


@pytest.mark.parametrize("corruption", ["kind", "missing", "conflicting"])
@pytest.mark.parametrize("entry", ["reopen", "step", "prepare", "reconcile"])
def test_r1_active_resolution_requires_exact_target_proof_before_any_authority(
    tmp_path: Path, corruption: str, entry: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=True)
        policy = RecoveryPolicy(
            allow_observed_completion=True, base_backoff_seconds=0.0
        )
        journal = open_run(path, backend)
        original = journal.actions()[0]
        try:
            await DurableExecutor(journal, backend, operator=operator).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=policy,
                model_bound=Resources(),
            )
            if corruption == "kind":
                with sqlite3.connect(path) as db:
                    record = json.loads(
                        db.execute("SELECT record_json FROM resolutions").fetchone()[0]
                    )
                    record["kind"] = "safe_retry"
                    db.execute(
                        "UPDATE resolutions SET record_json=?", (json.dumps(record),)
                    )
            else:
                with sqlite3.connect(operator.ledger.path) as db:
                    if corruption == "missing":
                        db.execute(
                            "DELETE FROM events WHERE kind='recovery_resolution'"
                        )
                    else:
                        proof = json.loads(
                            db.execute(
                                "SELECT evidence FROM events WHERE kind='recovery_resolution'"
                            ).fetchone()[0]
                        )
                        proof["digest"] = "conflicting-digest"
                        db.execute(
                            "INSERT INTO events(kind,evidence) VALUES ('recovery_resolution',?)",
                            (json.dumps(proof),),
                        )
            before = len(journal.reservations())
            with pytest.raises(ResumeError, match="exact committed target proof"):
                if entry == "reopen":
                    journal.close()
                    open_run(path, backend)
                else:
                    executor = DurableExecutor(journal, backend, operator=operator)
                    if entry == "step":
                        await executor.step(
                            model=MockModel(), action_id="new", model_bound=Resources()
                        )
                    elif entry == "prepare":
                        await executor.prepare_step(
                            model=MockModel(), action_id="new", model_bound=Resources()
                        )
                    else:
                        await executor.recover_and_continue(
                            assessor=FixedAssessment("not_satisfied"),
                            policy=policy,
                            model_bound=Resources(),
                            retry_model=MockModel(),
                            retry_bound=Resources(),
                        )
            if entry != "reopen":
                assert (
                    journal.actions()[0] == original
                    and len(journal.reservations()) == before
                )
            with sqlite3.connect(path) as db:
                intent, ack = db.execute(
                    "SELECT intent_json,ack_json FROM actions"
                ).fetchone()
                assert json.loads(intent) == original.action.model_dump(mode="json")
                assert original.acknowledgement is not None
                assert json.loads(ack) == original.acknowledgement.model_dump(
                    mode="json"
                )
            assert target.received_keys == ["ENTER"]
        finally:
            journal.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["frame", "native", "age", "epoch"])
@pytest.mark.parametrize("outcome", ["satisfied", "not_satisfied", "unknown"])
def test_r3_no_marker_assessment_rechecks_current_evidence_and_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, outcome: Any
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = VerifiedTestBackend(target)
        operator = fixture_operator(target.target_id)

        class Changed(FixedAssessment):
            async def assess(
                self, *, task: AgentTask, observation: Observation
            ) -> RecoveryAssessment:
                result = await super().assess(task=task, observation=observation)
                if change == "frame":
                    await backend.observe()
                elif change == "native":

                    async def guard(_frame: Observation) -> bool:
                        return False

                    monkeypatch.setattr(backend, "_recovery_guard", guard)
                elif change == "age":
                    await asyncio.sleep(0.25)
                else:
                    operator.cancel()
                    operator.resume()
                return result

        with open_run(tmp_path / "run", backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            operation = executor.reconcile(
                assessor=Changed(outcome),
                policy=RecoveryPolicy(
                    max_attempts=1, max_frame_age_seconds=0.2, base_backoff_seconds=0.0
                ),
                model_bound=Resources(model_calls=1, model_tokens=7),
            )
            if change == "epoch":
                with pytest.raises(ControlError, match="epoch"):
                    await operation
            else:
                result = await operation
                assert (
                    result.disposition == "exhausted"
                    and "post_assessment" in result.reason
                )
            state = journal.recovery.read()
            assert state is not None and state.phase != "complete"
            assert (
                journal.state().usage.model_tokens == 7 and target.received_keys == []
            )
            with pytest.raises(PendingActionError):
                journal.ready()

    asyncio.run(scenario())


@pytest.mark.parametrize("reopen", [False, True])
def test_r4_rejected_operator_does_not_pin_scope(tmp_path: Path, reopen: bool) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=True)
        wrong_backend = VerifiedTestBackend(MockTarget())
        wrong = fixture_operator(wrong_backend._target_id)
        policy = RecoveryPolicy(allow_observed_completion=True)
        journal = open_run(path, backend)
        try:
            with pytest.raises(ResumeError, match="another target"):
                await DurableExecutor(journal, backend, operator=wrong).reconcile(
                    assessor=FixedAssessment("satisfied"),
                    policy=policy,
                    model_bound=Resources(),
                )
            assert journal.recovery.read() is None
            if reopen:
                journal.close()
                journal = open_run(path, backend)
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=policy,
                model_bound=Resources(),
            )
            assert (
                result.disposition == "observed_completion"
                and target.received_keys == ["ENTER"]
            )
        finally:
            journal.close()

    asyncio.run(scenario())


def test_i1_repaired_settlement_still_requires_a_lifetime_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=True)
        policy = RecoveryPolicy(max_attempts=1, allow_observed_completion=True)
        with open_run(path, backend) as journal:
            with monkeypatch.context() as patch:

                def failed_activation(self: RecoveryStore, *args: Any) -> None:
                    raise OSError("injected activation loss after target commit")

                patch.setattr(RecoveryStore, "activate", failed_activation)
                with pytest.raises(OSError):
                    await DurableExecutor(
                        journal, backend, operator=operator
                    ).reconcile(
                        assessor=FixedAssessment("satisfied"),
                        policy=policy,
                        model_bound=Resources(),
                    )
            assert operator.ledger.state()[2] is None
        with open_run(path, backend) as journal:
            assessor = FixedAssessment("satisfied")
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(assessor=assessor, policy=policy, model_bound=Resources())
            assert (
                result.disposition == "exhausted" and "attempt_budget" in result.reason
            )
            assert (
                assessor.calls == 0
                and journal.unresolved() == ()
                and len(journal.pending()) == 1
            )

    asyncio.run(scenario())


def test_i1_clean_no_marker_checks_share_the_lifetime_attempt_limit(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        backend = VerifiedTestBackend(MockTarget())
        operator = fixture_operator(backend._target_id)
        policy = RecoveryPolicy(max_attempts=2, base_backoff_seconds=0.0)
        for number in range(3):
            with open_run(tmp_path / "run", backend) as journal:
                result = await DurableExecutor(
                    journal, backend, operator=operator
                ).reconcile(
                    assessor=FixedAssessment("not_satisfied"),
                    policy=policy,
                    model_bound=Resources(),
                )
                assert result.disposition == ("ready" if number < 2 else "exhausted")
                assert journal.recovery.read().attempts == min(number + 1, 2)  # type: ignore[union-attr]

    asyncio.run(scenario())


@pytest.mark.parametrize("inconsistent", ["phase", "marker", "revision"])
def test_i2_decision_rechecks_transactional_phase_marker_revision(
    tmp_path: Path, inconsistent: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend, operator = await leave_pending(
            tmp_path / "run", target, applied=True, risk="consequential"
        )
        with open_run(tmp_path / "run", backend) as journal:
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=RecoveryPolicy(),
                model_bound=Resources(),
            )
            assert (
                result.review is not None
                and result.observation is not None
                and result.assessment is not None
            )
            if inconsistent == "phase":
                journal.recovery.update("recovery_test_phase", phase="ready")
            state = journal.recovery.read()
            assert state is not None and state.marker is not None
            with pytest.raises(ResumeError, match="transition changed"):
                journal.recovery.decision(
                    action=journal.actions()[0].action,
                    marker="wrong" if inconsistent == "marker" else state.marker,
                    frame=result.observation,
                    kind="safe_retry",
                    authority="operator",
                    scope=state.scope,
                    epoch=operator.ledger.state()[1],
                    reason="test",
                    assessment=result.assessment,
                    expected_revision=state.revision + (inconsistent == "revision"),
                )
            assert (
                journal._db.execute("SELECT COUNT(*) FROM resolutions").fetchone()[0]
                == 0
            )
            assert operator.ledger.state()[2] == state.marker

    asyncio.run(scenario())


def test_i4_backoff_timeout_is_not_reported_as_read_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        backend = VerifiedTestBackend(MockTarget())
        operator = fixture_operator(backend._target_id)
        with open_run(tmp_path / "run", backend) as journal:
            journal._clock = lambda: journal._read().created_wall + 99.98
            policy = RecoveryPolicy(base_backoff_seconds=1.0)
            journal.recovery.configure(policy, operator.recovery_scope())
            journal.recovery.begin_attempt(None)
            assessor = FixedAssessment("satisfied")
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(assessor=assessor, policy=policy, model_bound=Resources())
            assert (
                result.disposition == "exhausted"
                and result.reason == "backoff_wait_timed_out"
            )
            assert assessor.calls == 0 and journal.recovery.read().attempts == 1  # type: ignore[union-attr]

    asyncio.run(scenario())


@pytest.mark.parametrize("corrupt", ["accounting", "reference"])
def test_i5_failed_v1_validation_rolls_back_migration_and_preserves_rows(
    tmp_path: Path, corrupt: str
) -> None:
    async def scenario() -> None:
        backend, _ = await leave_pending(tmp_path / "run", MockTarget(), applied=False)
        path = tmp_path / "run"
        v1(path)
        with sqlite3.connect(path) as db:
            if corrupt == "reference":
                db.execute("DELETE FROM observations")
            else:
                state = json.loads(
                    db.execute("SELECT state_json FROM runs").fetchone()[0]
                )
                state["usage"]["actions"] += 1
                db.execute("UPDATE runs SET state_json=?", (json.dumps(state),))
            before = {
                table: db.execute(f"SELECT * FROM {table}").fetchall()
                for table in (
                    "runs",
                    "events",
                    "actions",
                    "observations",
                    "reservations",
                )
            }
        with pytest.raises(ResumeError):
            open_run(path, backend)
        with sqlite3.connect(path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            assert not db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('recovery_state','resolutions')"
            ).fetchall()
            for table, rows in before.items():
                assert db.execute(f"SELECT * FROM {table}").fetchall() == rows

    asyncio.run(scenario())
