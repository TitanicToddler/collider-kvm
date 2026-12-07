"""Old rows survive migration; interrupted or corrupt recovery cannot reset limits."""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockTarget
from collider_kvm.contracts import KeyPress
from collider_kvm.journal.models import (
    JournalError,
    PendingActionError,
    Resources,
    ResumeError,
)
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.durable import DurableExecutor
from tests.journal_helpers import action_for
from tests.runtime_helpers import fixture_operator
from tests.test_journal_crashes import configuration, start, stop, wait_barrier
from tests.test_recovery import (
    FixedAssessment,
    VerifiedTestBackend,
    leave_pending,
    open_run,
)


def v1(path: Path) -> None:
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE commands")
        db.execute("DROP TABLE job")
        db.execute("DROP TABLE resolutions")
        db.execute("DROP TABLE recovery_state")
        db.execute("PRAGMA user_version=1")


def test_v1_additive_migration_preserves_all_original_evidence(tmp_path: Path) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "old.sqlite"
        backend, _ = await leave_pending(path, target, applied=True)
        with open_run(path, backend) as journal:
            journal.checkpoint(
                '{"completed_phase":"unchanged"}',
                expected_revision=journal.state().revision,
            )
            prior = journal.state()
            entries, reservations = journal.actions(), journal.reservations()
        v1(path)
        with open_run(path, backend) as journal:
            assert journal._db.execute("PRAGMA user_version").fetchone()[0] == 3
            assert (
                journal.actions() == entries and journal.reservations() == reservations
            )
            state = journal.state()
            assert state.checkpoint == prior.checkpoint
            assert state.usage.actions == prior.usage.actions == 1
            assert journal.recovery.read() is None and journal.pending() == entries
            with pytest.raises(PendingActionError):
                journal.ready()

    asyncio.run(scenario())


def test_actual_sigkill_during_migration_rolls_back_schema_then_can_resume(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        config = configuration(tmp_path, "migrate")
        with config.open() as journal:
            original = journal.state()
        v1(Path(config.path))
        process = await start(config)
        try:
            await wait_barrier(process, "migrate")
        finally:
            await stop(process)
        with sqlite3.connect(config.path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
            assert not {"resolutions", "recovery_state"} & tables
        with config.open() as journal:
            assert journal._db.execute("PRAGMA user_version").fetchone()[0] == 3
            assert journal.state().checkpoint == original.checkpoint
            assert journal.state().usage.actions == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("corruption", ["counter", "missing_state", "activation"])
def test_corrupt_recovery_accounting_or_activation_fails_closed(
    tmp_path: Path, corruption: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=True)
        with open_run(path, backend) as journal:
            await DurableExecutor(journal, backend, operator=operator).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=RecoveryPolicy(allow_observed_completion=True),
                model_bound=Resources(),
            )
        with sqlite3.connect(path) as db:
            if corruption == "missing_state":
                db.execute("DELETE FROM recovery_state")
            elif corruption == "activation":
                db.execute("UPDATE resolutions SET active_token=NULL")
            else:
                state = json.loads(
                    db.execute("SELECT state_json FROM recovery_state").fetchone()[0]
                )
                state["attempts"] = 0
                db.execute(
                    "UPDATE recovery_state SET state_json=?", (json.dumps(state),)
                )
        with pytest.raises(ResumeError):
            open_run(path, backend)
        assert target.received_keys == ["ENTER"]

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", ["claim_before_intent", "ack_before_marker_clear"])
def test_reconcile_surviving_target_marker_outside_journal_pending_set(
    tmp_path: Path, boundary: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = VerifiedTestBackend(target)
        operator = fixture_operator(target.target_id)
        path = tmp_path / "run"
        with open_run(path, backend) as journal:
            frame = await backend.observe()
            journal.record_observation(frame)
            action = action_for(journal, frame, "original")
            operator.ledger.claim(
                action, epoch=operator.ledger.state()[1], provenance=str(journal.path)
            )
            if boundary == "ack_before_marker_clear":
                journal.begin_action(action)
                ack = await backend.send(action)
                journal.record_acknowledgement(ack)
            original = journal.actions()
        with open_run(path, backend) as journal:
            assert journal.pending() == ()
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=RecoveryPolicy(allow_observed_completion=True),
                model_bound=Resources(),
            )
            assert result.disposition == "observed_completion"
            assert result.resolution is not None and result.resolution.action == action
            assert journal.actions() == original and operator.ledger.state()[2] is None
            current = await backend.observe()
            journal.record_observation(current)
            with pytest.raises(JournalError, match="single-use"):
                journal.begin_action(action_for(journal, current, "original"))
            assert target.received_keys == (
                ["ENTER"] if boundary == "ack_before_marker_clear" else []
            )

    asyncio.run(scenario())


def test_retry_budget_exhaustion_is_durable_and_blocks_new_input(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        policy = RecoveryPolicy(
            max_retries=0,
            base_backoff_seconds=0.0,
            repeatable_operations=(KeyPress(key="ENTER"),),
        )
        for _ in range(2):
            with open_run(path, backend) as journal:
                result = await DurableExecutor(
                    journal, backend, operator=operator
                ).recover_and_continue(
                    assessor=FixedAssessment("not_satisfied"),
                    policy=policy,
                    model_bound=Resources(model_calls=1, model_tokens=3),
                    retry_model=MockModel(),
                    retry_bound=Resources(),
                )
                assert (
                    result.disposition == "exhausted"
                    and "retry budget" in result.reason
                )
                state = journal.recovery.read()
                assert (
                    state is not None
                    and state.retries == 0
                    and state.phase == "exhausted"
                )
                with pytest.raises(PendingActionError):
                    journal.ready()
        assert target.received_keys == []

    asyncio.run(scenario())
