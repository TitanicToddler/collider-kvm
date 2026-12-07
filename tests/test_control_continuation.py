"""Review regressions: epoch interleavings and real host approval continuation."""

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from collider_kvm import control
from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    Action,
    ActionProposal,
    AgentTask,
    KeyPress,
    Observation,
)
from collider_kvm.control import ApprovalRequired, ControlError, OperatorContext
from collider_kvm.journal import Journal
from collider_kvm.journal.models import JournalError, OwnershipError, Resources
from collider_kvm.runtime import StepResult, execute_step
from collider_kvm.runtime.durable import DurableExecutor
from tests.journal_helpers import journal_task
from tests.runtime_helpers import fixture_operator


class CountingModel(MockModel):
    calls = 0

    async def propose(
        self, *, task: AgentTask, observation: Observation
    ) -> ActionProposal:
        self.calls += 1
        return await super().propose(task=task, observation=observation)


@asynccontextmanager
async def execution(
    variant: str,
    path: Path,
    backend: MockBackend,
    operator: OperatorContext,
    model: MockModel,
    clock: list[float] | None = None,
    bound: Resources | None = None,
) -> AsyncIterator[tuple[Callable[[], Awaitable[StepResult]], Journal | None]]:
    if variant == "ephemeral":

        async def run() -> StepResult:
            return await execute_step(
                task=journal_task(),
                backend=backend,
                operator=operator,
                model=model,
                run_id="prepared-run",
                action_id="prepared-action",
            )

        yield run, None
    else:
        with Journal(
            path,
            run_id="prepared-run",
            target_id=operator.target_id,
            task_version="1",
            task=journal_task(),
            clock=lambda: clock[0] if clock is not None else 100.0,
        ) as journal:
            executor = DurableExecutor(journal, backend, operator=operator)

            async def run() -> StepResult:
                return await executor.step(
                    model=model,
                    action_id="prepared-action",
                    model_bound=bound or Resources(),
                )

            yield run, journal


@pytest.mark.parametrize("stop", ["pause", "cancel", "takeover"])
def test_concurrent_phase_invalidation_never_resumes_a_stopped_target(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    target = MockTarget()
    MockBackend(target)
    phase = fixture_operator(target.target_id)
    stopper = fixture_operator(target.target_id)
    entered, stopped = threading.Event(), threading.Event()
    invalidate = phase.ledger.invalidate_phase

    def interleaved(*, phase: str, resource: str) -> None:
        entered.set()
        assert stopped.wait(2)
        invalidate(phase=phase, resource=resource)

    monkeypatch.setattr(phase.ledger, "invalidate_phase", interleaved)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            phase.set_phase, phase="different phase", resource="disk B"
        )
        assert entered.wait(2)
        getattr(stopper, stop)()
        stopped.set()
        pending.result(timeout=2)
    mode, epoch, marker = phase.ledger.state()
    assert (
        mode == {"pause": "paused", "cancel": "cancelled", "takeover": "takeover"}[stop]
    )
    assert epoch == 2 and marker is None


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
@pytest.mark.parametrize(
    "change", ["cancel_resume", "pause_resume", "takeover_resume", "phase"]
)
def test_waiting_proposal_cannot_adopt_a_new_epoch_before_monitor_poll(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    change: str,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(control, "CONTROL_POLL_SECONDS", 1.0)
        target = MockTarget()
        backend = MockBackend(target)
        operator, other = (
            fixture_operator(target.target_id),
            fixture_operator(target.target_id),
        )
        entered, finish = asyncio.Event(), asyncio.Event()

        class Waiting(CountingModel):
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                entered.set()
                await finish.wait()
                return await super().propose(task=task, observation=observation)

        model = Waiting()
        async with execution(variant, tmp_path / "run", backend, operator, model) as (
            run,
            journal,
        ):
            pending = asyncio.ensure_future(run())
            await asyncio.wait_for(entered.wait(), 1)
            if change == "phase":
                other.set_phase(
                    phase="new phase", resource="disk B", nondestructive=True
                )
            else:
                getattr(other, change.split("_")[0])()
                other.resume()
            finish.set()
            with pytest.raises(ControlError, match="changed"):
                await asyncio.wait_for(pending, 1)
            assert target.received_keys == [] and model.calls == 1
            assert operator.ledger.state()[2] is None
            if journal is not None:
                assert journal.state().usage.actions == 0
            # Explicit resume admits a new step, never the old proposal.
            if change != "phase":
                if journal is None:
                    await execute_step(
                        task=journal_task(),
                        backend=backend,
                        model=MockModel(),
                        run_id="new-run",
                        action_id="new-action",
                        operator=operator,
                    )
                else:
                    await DurableExecutor(journal, backend, operator=operator).step(
                        model=MockModel(),
                        action_id="new-action",
                        model_bound=Resources(),
                    )
                assert target.received_keys == ["ENTER"]

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
def test_real_request_approve_continue_uses_one_proposal_frame_and_reservation(
    tmp_path: Path, variant: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        operator = OperatorContext(
            target_id=target.target_id, phase="destructive prompt", resource="disk A"
        )
        model = CountingModel()
        clock = [100.0]
        bound = Resources(model_calls=1, model_tokens=7, cost_microusd=11)
        async with execution(
            variant, tmp_path / "run", backend, operator, model, clock, bound
        ) as (run, journal):
            with pytest.raises(ApprovalRequired) as required:
                await run()
            item = required.value.prepared
            assert item is not None
            with item:
                assert item.action == required.value.action
                assert item.before.geometry == required.value.geometry
                assert item.action.observation_id == item.before.observation_id
                assert model.calls == 1 and target.received_keys == []
                if journal is None:
                    with pytest.raises(OwnershipError):
                        await execute_step(
                            task=journal_task(),
                            backend=backend,
                            model=MockModel(),
                            run_id="competing",
                            action_id="other",
                            operator=fixture_operator(target.target_id),
                        )
                else:
                    assert len(journal.reservations()) == 1
                    assert journal.state().usage.actions == 0
                clock[0] = 103.0
                operator.approve(
                    required.value.action, geometry=required.value.geometry
                )
                result = await item.continue_step()
                assert result.before == item.before and result.action == item.action
                assert result.acknowledgement.status == "applied"
                with pytest.raises(ControlError, match="consumed"):
                    await item.continue_step()
            assert model.calls == 1 and target.received_keys == ["ENTER"]
            if journal is not None:
                usage = journal.state().usage
                assert (
                    usage.actions,
                    usage.model_calls,
                    usage.model_tokens,
                    usage.cost_microusd,
                ) == (1, 1, 7, 11)
                assert usage.elapsed_seconds == 3.0
                (reservation,) = journal.reservations()
                assert reservation.bound == bound and reservation.actual is None
                with pytest.raises(JournalError):
                    await run()
                assert model.calls == 1 and len(journal.reservations()) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
def test_approved_continuation_rejects_superseded_original_frame(
    tmp_path: Path, variant: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        operator = OperatorContext(
            target_id=target.target_id, phase="destructive prompt", resource="disk A"
        )
        model = CountingModel()
        async with execution(variant, tmp_path / "run", backend, operator, model) as (
            run,
            journal,
        ):
            with pytest.raises(ApprovalRequired) as required:
                await run()
            item = required.value.prepared
            assert item is not None
            with item:
                operator.approve(item.action, geometry=item.before.geometry)
                target.confirmed = True  # Private independent fixture mutation.
                newer = await backend.observe()
                assert newer.image_png != item.before.image_png
                result = await item.continue_step()
                assert (
                    result.action.observation_id
                    == item.before.observation_id
                    != newer.observation_id
                )
                assert result.acknowledgement.status == "rejected"
                assert result.acknowledgement.error is not None
                assert result.acknowledgement.error.code == "stale_observation"
            assert target.received_keys == [] and model.calls == 1
            if journal is not None:
                assert journal.state().usage.actions == 1
                assert len(journal.reservations()) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
@pytest.mark.parametrize(
    "change", ["observation", "timeout", "risk", "operation", "epoch", "context"]
)
def test_preparation_cannot_be_redeemed_with_mismatched_grant_or_control_epoch(
    tmp_path: Path, variant: str, change: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        operator = OperatorContext(
            target_id=target.target_id, phase="destructive prompt", resource="disk A"
        )
        model = CountingModel()
        async with execution(variant, tmp_path / "run", backend, operator, model) as (
            run,
            journal,
        ):
            with pytest.raises(ApprovalRequired) as required:
                await run()
            item = required.value.prepared
            assert item is not None
            with item:
                changes: dict[str, object] = {}
                if change == "observation":
                    changes["observation_id"] = "uninspected-frame"
                if change == "timeout":
                    changes["timeout_seconds"] = 11.0
                if change == "risk":
                    changes["risk"] = "consequential"
                if change == "operation":
                    changes["operation"] = KeyPress(key="ESC")
                if change == "epoch":
                    other = fixture_operator(target.target_id)
                    other.cancel()
                    other.resume()
                approver = (
                    fixture_operator(target.target_id)
                    if change == "context"
                    else operator
                )
                approver.approve(
                    Action.model_validate(item.action.model_copy(update=changes)),
                    geometry=item.before.geometry,
                )
                with pytest.raises(ControlError):
                    await item.continue_step()
            assert target.received_keys == [] and model.calls == 1
            assert operator.ledger.state()[2] is None
            if journal is not None:
                assert (
                    journal.state().usage.actions == 0
                    and len(journal.reservations()) == 1
                )

    asyncio.run(scenario())


def test_durable_preparation_cannot_outlive_its_original_journal_owner(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        operator = OperatorContext(
            target_id=target.target_id, phase="destructive", resource="disk A"
        )
        model = CountingModel()
        bound = Resources(model_calls=1, model_tokens=7, cost_microusd=11)
        async with execution(
            "durable", tmp_path / "run", backend, operator, model, bound=bound
        ) as (run, journal):
            with pytest.raises(ApprovalRequired) as required:
                await run()
            item = required.value.prepared
            assert item is not None
            operator.approve(item.action, geometry=item.before.geometry)
        with pytest.raises(OwnershipError):
            await item.continue_step()
        item.close()
        with Journal(
            tmp_path / "run",
            run_id="prepared-run",
            target_id=operator.target_id,
            task_version="1",
            task=journal_task(),
            clock=lambda: 100.0,
        ) as reopened:
            assert reopened.state().usage.model_tokens == 7
            assert reopened.state().usage.actions == 0
            assert len(reopened.reservations()) == 1
        assert model.calls == 1 and target.received_keys == []

    asyncio.run(scenario())
