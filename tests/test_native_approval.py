"""Actual host request/approve/continue against the original Chromium frame."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from collider_kvm.contracts import ActionProposal, AgentTask, KeyPress, Observation
from collider_kvm.control import ApprovalRequired, ControlError, OperatorContext
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.runtime import StepResult, execute_step
from collider_kvm.runtime.durable import DurableExecutor
from collider_kvm.simulator import open_simulator
from tests.journal_helpers import journal_task


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
@pytest.mark.parametrize("stale", [False, True])
def test_real_frame_approval_continues_once_without_replanning(
    tmp_path: Path, variant: str, stale: bool
) -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            operator = OperatorContext(
                target_id=(await sim.backend.status()).target_id,
                phase="synthetic destructive confirmation",
                resource="disposable fixture",
            )

            class Model:
                calls = 0

                async def propose(
                    self, *, task: AgentTask, observation: Observation
                ) -> ActionProposal:
                    assert observation.image_png
                    self.calls += 1
                    return ActionProposal(operation=KeyPress(key="ENTER"), risk="low")

            model = Model()

            async def exercise(run: Callable[[], Awaitable[StepResult]]) -> None:
                initial = await sim.snapshot_state()
                with pytest.raises(ApprovalRequired) as required:
                    await run()
                item = required.value.prepared
                assert item is not None
                with item:
                    operator.approve(item.action, geometry=item.before.geometry)
                    if stale:
                        # Evaluator-only target change; the planner sees only PNGs.
                        await sim._session.page.evaluate(
                            "() => document.getElementById('increment').click()"
                        )
                        fresh = await sim.backend.observe()
                        assert fresh.observation_id != item.before.observation_id
                        assert fresh.image_png != item.before.image_png
                    result = await item.continue_step()
                    assert result.before == item.before and result.action == item.action
                    assert result.acknowledgement.status == (
                        "rejected" if stale else "accepted"
                    )
                    if stale:
                        assert result.acknowledgement.error is not None
                        assert result.acknowledgement.error.code == "stale_observation"
                    with pytest.raises(ControlError):
                        await item.continue_step()
                assert model.calls == 1
                assert (await sim.snapshot_state()).counter == initial.counter + 1
                assert await sim.backend._input_idle()

            if variant == "ephemeral":

                async def run() -> StepResult:
                    return await execute_step(
                        task=journal_task(),
                        backend=sim.backend,
                        operator=operator,
                        model=model,
                        run_id="native-approval",
                        action_id="prepared",
                    )

                await exercise(run)
            else:
                with Journal(
                    tmp_path / "run",
                    run_id="native-approval",
                    target_id=operator.target_id,
                    task_version="1",
                    task=journal_task(),
                ) as journal:
                    executor = DurableExecutor(journal, sim.backend, operator=operator)

                    async def run() -> StepResult:
                        return await executor.step(
                            model=model, action_id="prepared", model_bound=Resources()
                        )

                    await exercise(run)
                    assert len(journal.reservations()) == len(journal.actions()) == 1

    asyncio.run(scenario())
