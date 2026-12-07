"""Offline browser wiring/effect check, not the four-task evaluation suite."""

import asyncio
import json
from dataclasses import asdict, dataclass

from collider_kvm.agent.mock import MockModel
from collider_kvm.contracts import AgentTask, TaskBudgets
from collider_kvm.control import OperatorContext
from collider_kvm.runtime import execute_step
from collider_kvm.simulator import SavedSimulatorState, open_simulator


@dataclass(frozen=True)
class SimulatorSmokeResult:
    success: bool
    keyboard_effect: bool
    reboot_preserved: bool
    saved_state_restored: bool
    backend: str = "simulator"
    model: str = "mock"


async def run_simulator_smoke() -> SimulatorSmokeResult:
    """Grade private fixture state independently of model/transport assertions."""
    task = AgentTask(
        task_id="simulator-foundation",
        goal="Increment the displayed counter once.",
        allowed_actions=("key_press",),
        budgets=TaskBudgets(
            max_actions=1,
            max_duration_seconds=15.0,
            max_model_calls=1,
            max_model_tokens=0,
            max_cost_usd=0.0,
        ),
    )
    async with open_simulator(seed=7) as simulator:
        before = await simulator.snapshot_state()
        step = await execute_step(
            task=task,
            backend=simulator.backend,
            model=MockModel(),
            run_id="simulator-smoke",
            action_id="increment-once",
            operator=OperatorContext(
                target_id=(await simulator.backend.status()).target_id,
                phase="fixture",
                resource="disposable simulator",
                nondestructive=True,
            ),
        )
        after = await simulator.snapshot_state()
        keyboard_effect = after.counter == before.counter + 1 and step.after is not None
        await simulator.reboot()
        rebooted = await simulator.snapshot_state()
        reboot_preserved = (
            rebooted.counter == after.counter
            and rebooted.enabled == after.enabled
            and rebooted.boots == after.boots + 1
        )
        serialized = (await simulator.save_state()).model_dump_json()
    saved = SavedSimulatorState.model_validate_json(serialized)
    async with open_simulator(saved_state=saved) as restored:
        saved_state_restored = await restored.snapshot_state() == saved
    return SimulatorSmokeResult(
        success=keyboard_effect and reboot_preserved and saved_state_restored,
        keyboard_effect=keyboard_effect,
        reboot_preserved=reboot_preserved,
        saved_state_restored=saved_state_restored,
    )


def main() -> int:
    result = asyncio.run(run_simulator_smoke())
    print(json.dumps(asdict(result), sort_keys=True))
    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
