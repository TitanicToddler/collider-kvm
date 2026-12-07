"""Exercise all five package boundaries with a deterministic offline fixture."""

import asyncio
import json
from dataclasses import asdict, dataclass

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import FaultConfiguration, TaskBudgets, TaskManifest
from collider_kvm.control import OperatorContext
from collider_kvm.runtime import execute_step


@dataclass(frozen=True)
class SmokeResult:
    success: bool
    actions_dispatched: int
    frame_changed: bool
    backend: str = "mock"
    model: str = "mock"


async def run_smoke(*, key: str = "ENTER") -> SmokeResult:
    """Grade fixture state independently of what the mock model proposed."""
    manifest = TaskManifest(
        task_id="mock-confirm",
        task_version="1",
        goal="Confirm the mock target.",
        setup_ref="mock-confirm/setup-v1",
        reset_ref="mock-confirm/reset-v1",
        success_oracle_ref="mock-confirm/target-confirmed-v1",
        allowed_actions=("key_press",),
        budgets=TaskBudgets(
            max_actions=1,
            max_duration_seconds=10.0,
            max_model_calls=1,
            max_model_tokens=0,
            max_cost_usd=0.0,
        ),
        faults=FaultConfiguration(),
    )
    target = MockTarget()
    step = await execute_step(
        task=manifest.agent_task(),
        backend=MockBackend(target),
        model=MockModel(key=key),
        run_id="smoke-run",
        action_id="smoke-action-1",
        operator=OperatorContext(
            target_id=target.target_id,
            phase="fixture",
            resource="disposable mock",
            nondestructive=True,
        ),
    )
    return SmokeResult(
        success=target.confirmed,
        actions_dispatched=len(target.received_keys),
        frame_changed=(
            step.after is not None and step.before.image_png != step.after.image_png
        ),
    )


def main() -> int:
    """Print stable JSON and return a nonzero status if the smoke check fails."""
    result = asyncio.run(run_smoke())
    print(json.dumps(asdict(result), sort_keys=True))
    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
