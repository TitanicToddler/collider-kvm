"""Round-2 R5/O1: synthetic persistent consistency, not hostile-Python isolation."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Literal

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockTarget
from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionProposal,
    AgentTask,
    Observation,
)
from collider_kvm.control import OperatorContext, TargetQuarantinedError
from collider_kvm.journal.models import BudgetExceeded, Resources, ResumeError
from collider_kvm.runtime.durable import DurableExecutor
from tests.runtime_helpers import fixture_operator
from tests.test_recovery import (
    FixedAssessment,
    VerifiedTestBackend,
    leave_pending,
    open_run,
)
from tests.test_recovery_continuations import policy


class CountingModel(MockModel):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def propose(
        self, *, task: AgentTask, observation: Observation
    ) -> ActionProposal:
        self.calls += 1
        return await super().propose(task=task, observation=observation)


class UnappliedLostReply(VerifiedTestBackend):
    async def send(self, action: Action) -> Acknowledgement:
        raise ConnectionError("synthetic unapplied lost reply")


def evidence(path: Path, operator: OperatorContext) -> dict[str, object]:
    with sqlite3.connect(path) as db, sqlite3.connect(operator.ledger.path) as ledger:
        return {
            "actions": db.execute("SELECT * FROM actions").fetchall(),
            "resolutions": db.execute("SELECT * FROM resolutions").fetchall(),
            "recovery_events": db.execute(
                "SELECT * FROM events WHERE kind LIKE 'recovery_%' ORDER BY seq"
            ).fetchall(),
            "target_events": ledger.execute(
                "SELECT * FROM events ORDER BY seq"
            ).fetchall(),
        }


async def interrupted_history(
    path: Path, *, depth: int = 1, satisfied: bool = False
) -> tuple[MockTarget, VerifiedTestBackend, OperatorContext]:
    target = MockTarget()
    backend, operator = await leave_pending(path, target, applied=False)
    fixed = policy(max_retries=depth)
    with open_run(path, backend) as journal:
        executor = DurableExecutor(journal, backend, operator=operator)
        await executor.reconcile(
            assessor=FixedAssessment("not_satisfied"),
            policy=fixed,
            model_bound=Resources(),
        )
        for number in range(depth):
            handle = await executor.prepare_step(
                model=MockModel(),
                action_id=f"abandoned:{number}",
                model_bound=Resources(),
            )
            handle.close()
            result = await executor.reconcile(
                assessor=FixedAssessment("not_satisfied"),
                policy=fixed,
                model_bound=Resources(),
            )
            assert result.disposition == "safe_retry"
        if satisfied:
            result = await executor.reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=fixed,
                model_bound=Resources(),
            )
            assert result.disposition == "observed_completion"
        assert target.received_keys == []
    return target, backend, operator


@pytest.mark.parametrize("access", ["reopen", "live_prepare"])
@pytest.mark.parametrize(
    "corruption",
    [
        "missing_owed",
        "missing_second_owed",
        "missing_satisfied_tail",
        "duplicate_satisfied_tail",
        "reordered_satisfied_tail",
        "reordered_chains",
        "transition_order",
    ],
)
def test_r5_complete_ordered_history_is_required_before_ordinary_preparation(
    tmp_path: Path, access: str, corruption: str
) -> None:
    async def scenario() -> None:
        path = tmp_path / "run"
        if corruption == "reordered_chains":
            target = MockTarget()
            backend, operator = await leave_pending(path, target, applied=False)
            with open_run(path, backend) as journal:
                await DurableExecutor(
                    journal, backend, operator=operator
                ).recover_and_continue(
                    assessor=FixedAssessment("not_satisfied"),
                    policy=policy(),
                    model_bound=Resources(),
                    retry_model=MockModel(),
                    retry_bound=Resources(),
                )
                lost = UnappliedLostReply(target)
                lost._generation = backend._generation
                await DurableExecutor(journal, lost, operator=operator).step(
                    model=MockModel(),
                    action_id="second-pending",
                    model_bound=Resources(),
                )
                backend._generation = lost._generation
                await DurableExecutor(journal, backend, operator=operator).reconcile(
                    assessor=FixedAssessment("not_satisfied"),
                    policy=policy(),
                    model_bound=Resources(),
                )
        else:
            target, backend, operator = await interrupted_history(
                path,
                depth=2 if corruption == "missing_second_owed" else 1,
                satisfied="satisfied_tail" in corruption,
            )
        keys_before = list(target.received_keys)
        opened = open_run(path, backend) if access == "live_prepare" else None
        model = CountingModel()
        try:
            before = evidence(path, operator)
            with sqlite3.connect(path) as db:
                state = json.loads(
                    db.execute("SELECT state_json FROM recovery_state").fetchone()[0]
                )
                chain = state["continuations"]
                if corruption in {
                    "missing_owed",
                    "missing_second_owed",
                    "missing_satisfied_tail",
                }:
                    state["continuations"] = chain[:-1]
                elif corruption == "duplicate_satisfied_tail":
                    state["continuations"] = [*chain, chain[-1]]
                elif corruption in {"reordered_satisfied_tail", "reordered_chains"}:
                    state["continuations"] = list(reversed(chain))
                else:
                    retry = db.execute(
                        "SELECT seq FROM events WHERE kind='recovery_retry'"
                    ).fetchone()[0]
                    interrupted = db.execute(
                        "SELECT seq FROM events WHERE kind='recovery_continuation_interrupted'"
                    ).fetchone()[0]
                    db.execute("UPDATE events SET seq=-1 WHERE seq=?", (retry,))
                    db.execute(
                        "UPDATE events SET seq=? WHERE seq=?", (retry, interrupted)
                    )
                    db.execute("UPDATE events SET seq=? WHERE seq=-1", (interrupted,))
                db.execute(
                    "UPDATE recovery_state SET state_json=?", (json.dumps(state),)
                )
            if corruption != "transition_order":
                assert evidence(path, operator) == before
            immutable = evidence(path, operator)
            with pytest.raises(ResumeError, match="continuation"):
                if opened is None:
                    with open_run(path, backend):
                        pass
                else:
                    await DurableExecutor(opened, backend, operator=operator).step(
                        model=model,
                        action_id="uncharged-replacement",
                        model_bound=Resources(),
                    )
            assert model.calls == 0 and target.received_keys == keys_before
            assert evidence(path, operator) == immutable
        finally:
            if opened is not None:
                opened.close()

    asyncio.run(scenario())


def test_r5_intact_rearmed_chain_exhausts_before_planning_and_fresh_satisfaction_is_valid(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        path = tmp_path / "exhausted"
        target, backend, operator = await interrupted_history(path)
        with open_run(path, backend) as journal:
            model = CountingModel()
            with pytest.raises(BudgetExceeded, match="retry budget"):
                await DurableExecutor(journal, backend, operator=operator).step(
                    model=model, action_id="replacement", model_bound=Resources()
                )
            assert model.calls == 0 and target.received_keys == []
            assert journal.recovery.read().retries == 1  # type: ignore[union-attr]
        path = tmp_path / "satisfied"
        target, backend, operator = await interrupted_history(path, satisfied=True)
        with open_run(path, backend) as journal:
            await DurableExecutor(journal, backend, operator=operator).step(
                model=MockModel(), action_id="ordinary", model_bound=Resources()
            )
            assert target.received_keys == ["ENTER"]
            state = journal.recovery.read()
            assert state is not None and state.retries == 1
            assert [c.phase for c in state.continuations] == [
                "interrupted",
                "completed",
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["satisfied", "not_satisfied"])
def test_r5_claim_before_intent_completes_a_charge_through_resolution_not_application(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Literal["satisfied", "not_satisfied"],
) -> None:
    async def scenario() -> None:
        path = tmp_path / "run"
        target = MockTarget()
        backend, operator = await leave_pending(path, target, applied=False)
        with open_run(path, backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            await executor.reconcile(
                assessor=FixedAssessment("not_satisfied"),
                policy=policy(),
                model_bound=Resources(),
            )
            original = journal.actions()
            with monkeypatch.context() as patch:

                def failed_intent(action: Action) -> None:
                    raise RuntimeError(
                        "synthetic claim committed before intent failure"
                    )

                patch.setattr(journal, "begin_action", failed_intent)
                with pytest.raises(RuntimeError, match="claim committed"):
                    await executor.step(
                        model=MockModel(),
                        action_id="claimed-without-intent",
                        model_bound=Resources(),
                    )
            assert (
                journal.actions() == original and operator.ledger.state()[2] is not None
            )
        with open_run(path, backend) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            result = await executor.reconcile(
                assessor=FixedAssessment(outcome),
                policy=policy(),
                model_bound=Resources(),
            )
            assert result.resolution is not None
            assert result.resolution.action.action_id == "claimed-without-intent"
            assert journal.actions() == original and target.received_keys == []
            state = journal.recovery.read()
            assert (
                state is not None
                and state.retries == 1
                and state.continuations[0].phase == "completed"
            )
            if outcome == "not_satisfied":
                with pytest.raises(BudgetExceeded):
                    await executor.prepare_step(
                        model=MockModel(), action_id="new-plan", model_bound=Resources()
                    )
            else:
                await executor.step(
                    model=MockModel(), action_id="ordinary", model_bound=Resources()
                )
                assert target.received_keys == ["ENTER"]
                assert journal.recovery.read().retries == 1  # type: ignore[union-attr]
        with open_run(path, backend) as journal:
            assert journal.actions()[0] == original[0]

    asyncio.run(scenario())


def test_o1_pending_filter_uses_proof_bound_action_not_mutable_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        path = tmp_path / "run"
        target = MockTarget()
        backend = VerifiedTestBackend(target)
        operator = fixture_operator(target.target_id)
        with open_run(path, backend) as journal:
            with monkeypatch.context() as patch:

                def failed_intent(action: Action) -> None:
                    raise RuntimeError("synthetic claim-only boundary")

                patch.setattr(journal, "begin_action", failed_intent)
                with pytest.raises(RuntimeError):
                    await DurableExecutor(journal, backend, operator=operator).step(
                        model=MockModel(), action_id="A", model_bound=Resources()
                    )
            await DurableExecutor(journal, backend, operator=operator).reconcile(
                assessor=FixedAssessment("satisfied"),
                policy=policy(),
                model_bound=Resources(),
            )
            lost = UnappliedLostReply(target)
            lost._generation = backend._generation
            await DurableExecutor(journal, lost, operator=operator).step(
                model=MockModel(), action_id="B", model_bound=Resources()
            )
            original = journal.actions()
            marker = operator.ledger.state()[2]
            with sqlite3.connect(path) as db:
                db.execute("UPDATE resolutions SET action_id='B'")
            assert journal.unresolved() == original
            model = CountingModel()
            with pytest.raises(TargetQuarantinedError):
                await DurableExecutor(journal, backend, operator=operator).step(
                    model=model, action_id="C", model_bound=Resources()
                )
            assert model.calls == 0 and journal.actions() == original
            assert operator.ledger.state()[2] == marker and target.received_keys == []
        with pytest.raises(ResumeError, match="immutable input evidence"):
            open_run(path, backend)

    asyncio.run(scenario())
