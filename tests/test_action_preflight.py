"""Known journal rejection must precede claim; post-claim uncertainty stays put."""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import Acknowledgement, Action, KeyPress, ReleaseAll
from collider_kvm.control import OperatorContext, TargetQuarantinedError
from collider_kvm.journal import Journal
from collider_kvm.journal.models import (
    BudgetExceeded,
    JournalError,
    PendingActionError,
    Resources,
)
from collider_kvm.runtime.durable import DurableExecutor
from tests.journal_helpers import journal_task
from tests.test_control_continuation import CountingModel


class RecordingBackend(MockBackend):
    sends = 0

    async def send(self, action: Action) -> Acknowledgement:
        self.sends += 1
        return await super().send(action)


def ledger_events(operator: OperatorContext) -> list[tuple[int, str, str]]:
    with sqlite3.connect(operator.ledger.path) as reader:
        return reader.execute(
            "SELECT seq,kind,evidence FROM events ORDER BY seq"
        ).fetchall()


@pytest.mark.parametrize("exhausted", ["elapsed", "action_slot"])
def test_approval_wait_budget_rejection_preserves_charges_without_new_target_marker(
    tmp_path: Path,
    exhausted: str,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = RecordingBackend(target)
        operator = OperatorContext(
            target_id=target.target_id,
            phase="synthetic confirmation",
            resource="disposable fixture",
        )
        clock = [100.0]
        bound = Resources(model_calls=1, model_tokens=7, cost_microusd=11)
        model = CountingModel()
        with Journal(
            tmp_path / "run",
            run_id="preflight",
            target_id=target.target_id,
            task_version="1",
            task=journal_task(max_actions=1, max_duration_seconds=10.0),
            clock=lambda: clock[0],
        ) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            with await executor.prepare_step(
                model=model, action_id="waiting", model_bound=bound
            ) as waiting:
                if exhausted == "elapsed":
                    clock[0] = 111.0
                else:
                    clock[0] = 101.0
                    with await executor.prepare_step(
                        model=model, action_id="interleaved", model_bound=bound
                    ) as other:
                        operator.approve(other.action, geometry=other.before.geometry)
                        assert (
                            await other.continue_step()
                        ).acknowledgement.status == "applied"
                    clock[0] = 103.0
                sends, keys = backend.sends, list(target.received_keys)
                reservations = journal.reservations()
                events = ledger_events(operator)
                assert operator.ledger.state()[2] is None
                operator.approve(waiting.action, geometry=waiting.before.geometry)
                with pytest.raises(BudgetExceeded):
                    await waiting.continue_step()
                assert backend.sends == sends and target.received_keys == keys
                assert journal.pending() == ()
                assert all(
                    entry.action.action_id != "waiting" for entry in journal.actions()
                )
                assert operator.ledger.state()[2] is None
                assert ledger_events(operator) == events
                assert operator.ledger.ready() == 0
                # Read persisted state without a state() call masking lost time.
                usage = journal._read().usage
                count = 1 if exhausted == "elapsed" else 2
                assert (usage.model_calls, usage.model_tokens, usage.cost_microusd) == (
                    count,
                    7 * count,
                    11 * count,
                )
                assert usage.actions == (1 if exhausted == "action_slot" else 0)
                assert usage.elapsed_seconds == clock[0] - 100.0
                assert journal.reservations() == reservations
                assert all(
                    reservation.bound == bound and reservation.actual is None
                    for reservation in reservations
                )
                assert model.calls == count

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "ineligible", ["duplicate", "pending", "run", "target", "allowlist"]
)
def test_preflight_and_authoritative_intent_share_neighboring_eligibility_checks(
    tmp_path: Path,
    ineligible: str,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = RecordingBackend(target)
        clock = [100.0]
        with Journal(
            tmp_path / "run",
            run_id="eligibility",
            target_id=target.target_id,
            task_version="1",
            task=journal_task(),
            clock=lambda: clock[0],
        ) as journal:
            frame = await backend.observe()
            journal.record_observation(frame)
            journal.reserve_model("retained", Resources(model_calls=1, model_tokens=7))
            candidate = Action(
                run_id="eligibility",
                action_id="candidate",
                target_id=frame.target_id,
                observation_id=frame.observation_id,
                connection_generation=frame.connection_generation,
                operation=KeyPress(key="ENTER"),
                risk="low",
            )
            if ineligible in {"duplicate", "pending"}:
                existing = candidate.model_copy(update={"action_id": "existing"})
                journal.begin_action(existing)
                if ineligible == "duplicate":
                    journal.record_acknowledgement(await backend.send(existing))
                    candidate = existing
            if ineligible == "run":
                candidate = candidate.model_copy(update={"run_id": "different"})
            if ineligible == "target":
                candidate = candidate.model_copy(update={"target_id": "different"})
            if ineligible == "allowlist":
                candidate = candidate.model_copy(update={"operation": ReleaseAll()})
            actions, reservations, sends = (
                journal.actions(),
                journal.reservations(),
                backend.sends,
            )
            clock[0] = 102.0
            error = PendingActionError if ineligible == "pending" else JournalError
            for check in (journal.preflight_action, journal.begin_action):
                with pytest.raises(error):
                    check(candidate)
                assert (
                    journal.actions() == actions
                    and journal.reservations() == reservations
                )
                assert backend.sends == sends
                assert journal._read().usage.elapsed_seconds == 2.0
                assert journal._read().usage.model_tokens == 7

    asyncio.run(scenario())


def test_limit_crossing_after_preflight_still_retains_the_claimed_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = RecordingBackend(target)
        operator = OperatorContext(
            target_id=target.target_id,
            phase="synthetic confirmation",
            resource="disposable fixture",
        )
        clock = [100.0]
        with Journal(
            tmp_path / "run",
            run_id="crossing",
            target_id=target.target_id,
            task_version="1",
            task=journal_task(max_duration_seconds=10.0),
            clock=lambda: clock[0],
        ) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            with await executor.prepare_step(
                model=MockModel(), action_id="waiting", model_bound=Resources()
            ) as item:
                operator.approve(item.action, geometry=item.before.geometry)
                claim = operator.ledger.claim

                def claim_then_expire(
                    action: Action, *, epoch: int, provenance: str
                ) -> str:
                    token = claim(action, epoch=epoch, provenance=provenance)
                    clock[0] = 111.0
                    return token

                monkeypatch.setattr(operator.ledger, "claim", claim_then_expire)
                with pytest.raises(BudgetExceeded):
                    await item.continue_step()
                assert backend.sends == 0 and target.received_keys == []
                assert journal.actions() == () and journal.pending() == ()
                assert operator.ledger.state()[2] is not None
                with pytest.raises(TargetQuarantinedError):
                    operator.ledger.ready()

    asyncio.run(scenario())
