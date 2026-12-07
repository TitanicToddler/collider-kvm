"""R5: a particular owed continuation is charged at every durable preparation API."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockTarget
from collider_kvm.contracts import KeyPress
from collider_kvm.control import TargetLedger
from collider_kvm.evaluation.recovery_demo import CrashStage, DemoStart, run_process
from collider_kvm.evaluation.recovery_policy import calibrate
from collider_kvm.journal.models import (
    BudgetExceeded,
    JournalError,
    PendingActionError,
    Resources,
    ResumeError,
)
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.durable import DispatchPersistenceError, DurableExecutor
from collider_kvm.simulator.faults import (
    FaultEvent,
    FaultSchedule,
    open_fault_simulator,
)
from tests.test_recovery import FixedAssessment, leave_pending, open_run


def policy(**kwargs: Any) -> RecoveryPolicy:
    return RecoveryPolicy(
        base_backoff_seconds=0.0,
        allow_observed_completion=True,
        repeatable_operations=(KeyPress(key="ENTER"),),
        **kwargs,
    )


@pytest.mark.parametrize("api", ["step", "prepare_step"])
def test_r5_zero_retry_budget_blocks_shared_preparation_before_planning(
    tmp_path: Path, api: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend, operator = await leave_pending(tmp_path / "run", target, applied=False)
        with open_run(tmp_path / "run", backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            assert (
                await executor.reconcile(
                    assessor=FixedAssessment("not_satisfied"),
                    policy=policy(max_retries=0),
                    model_bound=Resources(),
                )
            ).disposition == "safe_retry"
            before = journal.reservations()
            with pytest.raises(BudgetExceeded, match="retry budget"):
                await getattr(executor, api)(
                    model=MockModel(),
                    action_id="ordinary-api",
                    model_bound=Resources(model_calls=1, model_tokens=7),
                )
            assert journal.reservations() == before and target.received_keys == []
            assert journal.recovery.read().phase == "exhausted"  # type: ignore[union-attr]

    asyncio.run(scenario())


@pytest.mark.parametrize("api", ["step", "prepare_step", "recover_and_continue"])
def test_r5_completed_retry_does_not_authorize_another_on_clean_restart(
    tmp_path: Path, api: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        fixed = policy()
        with open_run(path, backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            if api == "recover_and_continue":
                await executor.recover_and_continue(
                    assessor=FixedAssessment("not_satisfied"),
                    policy=fixed,
                    model_bound=Resources(),
                    retry_model=MockModel(),
                    retry_bound=Resources(),
                )
            else:
                await executor.reconcile(
                    assessor=FixedAssessment("not_satisfied"),
                    policy=fixed,
                    model_bound=Resources(),
                )
                result = await getattr(executor, api)(
                    model=MockModel(), action_id="continuation", model_bound=Resources()
                )
                if api == "prepare_step":
                    await result.continue_step()
            state = journal.recovery.read()
            assert (
                state is not None
                and state.retries == 1
                and state.continuations[-1].phase == "completed"
            )
        with open_run(path, backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            result = await executor.recover_and_continue(
                assessor=FixedAssessment("not_satisfied"),
                policy=fixed,
                model_bound=Resources(),
                retry_model=MockModel(),
                retry_bound=Resources(),
            )
            assert result.disposition == "ready" and result.retry is None
            assert target.received_keys == ["ENTER"]
            await executor.step(
                model=MockModel(),
                action_id="later-ordinary-work",
                model_bound=Resources(),
            )
            assert target.received_keys == ["ENTER", "ENTER"]
            assert journal.recovery.read().retries == 1  # type: ignore[union-attr]

    asyncio.run(scenario())


def test_r5_ack_and_continuation_completion_roll_back_together(tmp_path: Path) -> None:
    async def scenario() -> None:
        target = MockTarget()
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, target, applied=False)
        with open_run(path, backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            await executor.reconcile(
                assessor=FixedAssessment("not_satisfied"),
                policy=policy(),
                model_bound=Resources(),
            )
            journal._db.execute(
                "CREATE TEMP TRIGGER abort_completion BEFORE UPDATE ON recovery_state WHEN json_extract(NEW.state_json,'$.continuations[0].phase')='completed' BEGIN SELECT RAISE(ABORT,'injected completion commit failure'); END"
            )
            with pytest.raises(DispatchPersistenceError):
                await executor.step(
                    model=MockModel(), action_id="continuation", model_bound=Resources()
                )
            assert journal.actions()[-1].acknowledgement is None
            assert journal.recovery.read().continuations[-1].phase == "reserved"  # type: ignore[union-attr]
        with open_run(path, backend) as journal:
            result = await DurableExecutor(
                journal, backend, operator=operator
            ).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=policy(),
                model_bound=Resources(),
            )
            assert result.disposition == "observed_completion"
            assert journal.recovery.read().continuations[-1].phase == "completed"  # type: ignore[union-attr]
            assert target.received_keys == ["ENTER"] and journal.unresolved() == ()

    asyncio.run(scenario())


@pytest.mark.parametrize("budget", [1, 2])
def test_r5_death_after_reservation_never_enables_an_uncharged_plan(
    tmp_path: Path, budget: int
) -> None:
    async def scenario() -> None:
        initial, completed = await calibrate()
        async with open_fault_simulator(
            FaultSchedule(
                seed=0,
                events=(
                    FaultEvent(
                        event_id="outage",
                        kind="disconnect",
                        phase="before_apply",
                        occurrence=1,
                    ),
                ),
            )
        ) as target:
            config = DemoStart(
                path=str(tmp_path / "run.sqlite"),
                run_id=f"reserved-death:{uuid4().hex}",
                target_id=(await target.backend.status()).target_id,
                epoch=uuid4().hex,
                initial_png=initial,
                completed_png=completed,
                phase="dispatch",
                max_retries=budget,
            )
            await run_process(config, target, tmp_path / "original")
            killed = await run_process(
                config.model_copy(
                    update={
                        "phase": "recover",
                        "crash": "continuation_reserved",
                        "epoch": uuid4().hex,
                    }
                ),
                target,
                tmp_path / "reserved",
            )
            assert killed.returncode == -9
            final = await run_process(
                config.model_copy(update={"phase": "recover", "epoch": uuid4().hex}),
                target,
                tmp_path / "resumed",
            )
            assert final.result is not None and final.returncode == 0
            assert final.result["disposition"] == (
                "exhausted" if budget == 1 else "safe_retry"
            )
            assert final.result["retries"] == budget
            assert final.input_requests == budget - 1
            with config.journal() as journal:
                state = journal.recovery.read()
                assert (
                    state is not None and state.continuations[0].phase == "interrupted"
                )
                assert state.continuations[-1].phase == (
                    "owed" if budget == 1 else "completed"
                )

    asyncio.run(scenario())


def test_r5_fresh_satisfaction_can_fulfil_an_unreserved_obligation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend, operator = await leave_pending(tmp_path / "run", target, applied=False)
        with open_run(tmp_path / "run", backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            await executor.reconcile(
                assessor=FixedAssessment("not_satisfied"),
                policy=policy(),
                model_bound=Resources(),
            )
            result = await executor.reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=policy(),
                model_bound=Resources(),
            )
            assert result.disposition == "observed_completion"
            assert journal.recovery.read().continuations[-1].phase == "completed"  # type: ignore[union-attr]
        with open_run(tmp_path / "run", backend) as journal:
            await DurableExecutor(journal, backend, operator=operator).step(
                model=MockModel(), action_id="ordinary", model_bound=Resources()
            )
            assert journal.recovery.read().retries == 0  # type: ignore[union-attr]
            assert target.received_keys == ["ENTER"]

    asyncio.run(scenario())


def test_r5_abandoned_preparation_requires_a_new_charge_and_invalidates_old_handle(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend, operator = await leave_pending(tmp_path / "run", target, applied=False)
        with open_run(tmp_path / "run", backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            fixed = policy(max_retries=2)
            await executor.reconcile(
                assessor=FixedAssessment("not_satisfied"),
                policy=fixed,
                model_bound=Resources(),
            )
            old = await executor.prepare_step(
                model=MockModel(),
                action_id="abandoned",
                model_bound=Resources(model_calls=1, model_tokens=7),
            )
            with pytest.raises(PendingActionError):
                await executor.prepare_step(
                    model=MockModel(), action_id="unaccounted", model_bound=Resources()
                )
            result = await executor.reconcile(
                assessor=FixedAssessment("not_satisfied"),
                policy=fixed,
                model_bound=Resources(),
            )
            assert result.disposition == "safe_retry"
            with pytest.raises(JournalError, match="single-use"):
                await old.continue_step()
            await executor.step(
                model=MockModel(),
                action_id="replacement",
                model_bound=Resources(model_calls=1, model_tokens=7),
            )
            state = journal.recovery.read()
            assert state is not None and state.retries == 2
            assert [c.phase for c in state.continuations] == [
                "interrupted",
                "completed",
            ]
            assert (
                journal.state().usage.model_tokens == 14
                and target.received_keys == ["ENTER"]
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "corruption", ["lost_history", "completed_without_evidence", "wrong_action"]
)
def test_r5_reopen_rejects_inconsistent_continuation_accounting(
    tmp_path: Path, corruption: str
) -> None:
    async def scenario() -> None:
        path = tmp_path / "run"
        backend, operator = await leave_pending(path, MockTarget(), applied=False)
        with open_run(path, backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            await executor.reconcile(
                assessor=FixedAssessment("not_satisfied"),
                policy=policy(),
                model_bound=Resources(),
            )
            prepared = await executor.prepare_step(
                model=MockModel(), action_id="continuation", model_bound=Resources()
            )
            prepared.close()
        with sqlite3.connect(path) as db:
            state = json.loads(
                db.execute("SELECT state_json FROM recovery_state").fetchone()[0]
            )
            if corruption == "lost_history":
                state["continuations"] = []
            elif corruption == "wrong_action":
                state["continuations"][0]["action_id"] = "other"
            else:
                state["continuations"][0]["phase"] = "completed"
            db.execute("UPDATE recovery_state SET state_json=?", (json.dumps(state),))
        with pytest.raises(ResumeError):
            open_run(path, backend)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "crash", ["continuation_reserved", "prepared", "before_retry_send", "retry_ack"]
)
def test_r5_actual_sigkill_at_continuation_boundaries_preserves_specific_obligation(
    tmp_path: Path, crash: CrashStage
) -> None:
    async def scenario() -> None:
        initial, completed = await calibrate()
        schedule = FaultSchedule(
            seed=0,
            events=(
                FaultEvent(
                    event_id="outage",
                    kind="disconnect",
                    phase="before_apply",
                    occurrence=1,
                ),
            ),
        )
        async with open_fault_simulator(schedule) as target:
            config = DemoStart(
                path=str(tmp_path / "run.sqlite"),
                run_id=f"continuation:{uuid4().hex}",
                target_id=(await target.backend.status()).target_id,
                epoch=uuid4().hex,
                initial_png=initial,
                completed_png=completed,
                phase="dispatch",
                max_retries=2,
            )
            original = await run_process(config, target, tmp_path / "original")
            assert original.returncode == -9
            interrupted = await run_process(
                config.model_copy(
                    update={"phase": "recover", "crash": crash, "epoch": uuid4().hex}
                ),
                target,
                tmp_path / "interrupted",
            )
            assert interrupted.returncode == -9 and interrupted.barrier == crash
            with config.journal() as journal:
                state = journal.recovery.read()
                assert state is not None and state.retries == 1
                assert state.continuations[0].phase == (
                    "completed" if crash == "retry_ack" else "reserved"
                )
                if crash == "retry_ack":
                    assert TargetLedger(config.target_id).state()[2] is not None
                else:
                    with pytest.raises(PendingActionError):
                        journal.ready()
            resumed = await run_process(
                config.model_copy(update={"phase": "recover", "epoch": uuid4().hex}),
                target,
                tmp_path / "resumed",
            )
            assert resumed.returncode == 0 and resumed.result is not None
            assert resumed.result["disposition"] == (
                "observed_completion" if crash == "retry_ack" else "safe_retry"
            )
            assert resumed.result["retries"] == (1 if crash == "retry_ack" else 2)
            assert resumed.input_requests + interrupted.input_requests == 1
            with config.journal() as journal:
                assert (
                    journal.actions()[0].acknowledgement is None
                    and journal.unresolved() == ()
                )
                state = journal.recovery.read()
                assert (
                    state is not None and state.continuations[-1].phase == "completed"
                )
                assert state.continuations[0].phase == (
                    "interrupted"
                    if crash in {"continuation_reserved", "prepared"}
                    else "completed"
                )

    asyncio.run(scenario())
