"""Real screenshot/HID recovery; private state is used only for independent checks."""

import asyncio
from pathlib import Path
from typing import Literal

import pytest

from collider_kvm.contracts import CoordinateTransform, Dimensions, PointerMove
from collider_kvm.control import OperatorContext
from collider_kvm.evaluation.recovery_policy import (
    ImageTemplateAssessor,
    PointerModel,
    calibrate,
    pointer_task,
)
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.durable import DurableExecutor
from collider_kvm.simulator.faults import (
    FaultEvent,
    FaultSchedule,
    open_fault_simulator,
)
from tests.test_recovery import FixedAssessment


@pytest.mark.parametrize("fault", ["stale_frame", "auth_expiry", "resolution"])
def test_recovery_faults_require_fresh_video_auth_and_current_geometry(
    tmp_path: Path, fault: Literal["stale_frame", "auth_expiry", "resolution"]
) -> None:
    async def scenario() -> None:
        initial, completed = await calibrate()
        geometry = CoordinateTransform(
            native=Dimensions(width=800, height=600),
            preview=Dimensions(width=400, height=300),
        )
        events = [
            FaultEvent(
                event_id="outage",
                kind="auth_expiry" if fault == "auth_expiry" else "disconnect",
                phase="before_apply",
                occurrence=1,
            )
        ]
        if fault != "auth_expiry":
            events.append(
                FaultEvent(
                    event_id="read-fault",
                    kind=fault,
                    phase="before_observe",
                    occurrence=2,
                    geometry=geometry if fault == "resolution" else None,
                )
            )
        async with open_fault_simulator(
            FaultSchedule(seed=0, events=tuple(events))
        ) as target:
            identity = (await target.backend.status()).target_id
            operator = OperatorContext(
                target_id=identity,
                phase="disposable pointer fixture",
                resource="synthetic viewport",
                nondestructive=True,
            )
            with Journal(
                tmp_path / "run",
                run_id="fault-recovery",
                target_id=identity,
                task_version="1",
                task=pointer_task(),
                retain_images=True,
            ) as journal:
                executor = DurableExecutor(journal, target.backend, operator=operator)
                original = await executor.step(
                    model=PointerModel(), action_id="original", model_bound=Resources()
                )
                assert original.acknowledgement.status == "uncertain"
                assessor = (
                    FixedAssessment("not_satisfied")
                    if fault == "resolution"
                    else ImageTemplateAssessor(initial, completed)
                )
                result = await executor.recover_and_continue(
                    assessor=assessor,
                    policy=RecoveryPolicy(
                        base_backoff_seconds=0.0,
                        refresh_auth=True,
                        repeatable_operations=(original.action.operation,),
                    ),
                    model_bound=Resources(model_calls=1, model_tokens=7),
                    retry_model=PointerModel(),
                    retry_bound=Resources(),
                )
                assert result.disposition == "safe_retry" and result.retry is not None
                state = journal.recovery.read()
                assert state is not None and state.attempts == (
                    2 if fault == "stale_frame" else 1
                )
                assert journal.state().usage.model_tokens == 7
                assert journal.actions()[0].acknowledgement == original.acknowledgement
                if fault == "resolution":
                    assert result.retry.before.geometry == geometry
                    assert result.retry.action.operation != original.action.operation
                    assert isinstance(result.retry.action.operation, PointerMove)
                    expected = geometry.to_native(result.retry.action.operation.point)
                    actual = (await target._session.snapshot()).last_pointer
                    assert actual is not None and (actual.x, actual.y) == (
                        expected.x,
                        expected.y,
                    )

    asyncio.run(scenario())


def test_auth_failure_exhausts_persistent_attempts_without_assessment_or_input(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(
            FaultSchedule(
                seed=0,
                events=(
                    FaultEvent(
                        event_id="auth",
                        kind="auth_expiry",
                        phase="before_apply",
                        occurrence=1,
                    ),
                ),
            )
        ) as target:
            identity = (await target.backend.status()).target_id
            operator = OperatorContext(
                target_id=identity,
                phase="disposable pointer fixture",
                resource="synthetic viewport",
                nondestructive=True,
            )
            with Journal(
                tmp_path / "run",
                run_id="auth-failure",
                target_id=identity,
                task_version="1",
                task=pointer_task(),
            ) as journal:
                executor = DurableExecutor(journal, target.backend, operator=operator)
                await executor.step(
                    model=PointerModel(), action_id="original", model_bound=Resources()
                )
                assessor = FixedAssessment("satisfied")
                result = await executor.reconcile(
                    assessor=assessor,
                    policy=RecoveryPolicy(
                        max_attempts=2, base_backoff_seconds=0.0, refresh_auth=False
                    ),
                    model_bound=Resources(model_calls=1, model_tokens=7),
                )
                assert result.disposition == "exhausted" and assessor.calls == 0
                assert journal.state().usage.model_tokens == 0
                assert operator.ledger.state()[2] is not None
                assert (await target._session.snapshot()).last_pointer is None

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before_apply", "after_apply"])
def test_real_transport_outage_reconciles_from_images_then_retries_only_when_needed(
    tmp_path: Path, phase: Literal["before_apply", "after_apply"]
) -> None:
    async def scenario() -> None:
        initial, completed = await calibrate()
        schedule = FaultSchedule(
            seed=0,
            events=(
                FaultEvent(
                    event_id="outage", kind="disconnect", phase=phase, occurrence=1
                ),
            ),
        )
        async with open_fault_simulator(schedule) as target:
            identity = (await target.backend.status()).target_id
            operator = OperatorContext(
                target_id=identity,
                phase="disposable pointer fixture",
                resource="synthetic viewport",
                nondestructive=True,
            )
            path = tmp_path / "run"
            task = pointer_task()
            with Journal(
                path,
                run_id="native-recovery",
                target_id=identity,
                task_version="1",
                task=task,
                retain_images=True,
            ) as journal:
                executor = DurableExecutor(journal, target.backend, operator=operator)
                before = await executor.step(
                    model=PointerModel(), action_id="original", model_bound=Resources()
                )
                assert before.acknowledgement.status == "uncertain"
                original = journal.actions()[0]
                # Restart the durable owner against the SAME surviving target.
            with Journal(
                path,
                run_id="native-recovery",
                target_id=identity,
                task_version="1",
                task=task,
                retain_images=True,
            ) as journal:
                result = await DurableExecutor(
                    journal, target.backend, operator=operator
                ).recover_and_continue(
                    assessor=ImageTemplateAssessor(initial, completed),
                    policy=RecoveryPolicy(
                        base_backoff_seconds=0.0,
                        allow_observed_completion=True,
                        repeatable_operations=(before.action.operation,),
                    ),
                    model_bound=Resources(),
                    retry_model=PointerModel(),
                    retry_bound=Resources(),
                )
                assert result.disposition == (
                    "safe_retry" if phase == "before_apply" else "observed_completion"
                ), result.reason
                assert (result.retry is not None) == (phase == "before_apply")
                assert journal.actions()[0] == original and journal.unresolved() == ()
                assert (
                    result.observation is not None
                    and result.observation.connection_generation
                    > before.action.connection_generation
                )
                assert operator.ledger.state()[2] is None
                private = await target._session.snapshot()
                assert isinstance(before.action.operation, PointerMove)
                point = result.observation.geometry.to_native(
                    before.action.operation.point
                )
                assert private.last_pointer is not None
                assert (private.last_pointer.x, private.last_pointer.y) == (
                    point.x,
                    point.y,
                )

    asyncio.run(scenario())
