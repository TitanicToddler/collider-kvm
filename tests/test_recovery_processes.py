"""Real SIGKILL/restarted policy processes with a surviving Chromium target."""

import asyncio
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest

from collider_kvm.evaluation.recovery_demo import (
    CrashStage,
    DemoStart,
    run_demo,
    run_process,
)
from collider_kvm.evaluation.recovery_policy import calibrate
from collider_kvm.simulator.faults import (
    FaultEvent,
    FaultSchedule,
    open_fault_simulator,
)


@pytest.mark.parametrize("phase", ["before_apply", "after_apply"])
@pytest.mark.parametrize("crash", ["none", "attempt", "decision", "target_commit"])
def test_restarted_executor_reconciles_and_survives_reconciliation_crashes(
    tmp_path: Path,
    phase: Literal["before_apply", "after_apply"],
    crash: CrashStage,
) -> None:
    result = asyncio.run(run_demo(tmp_path, phase=phase, reconciliation_crash=crash))
    assert result["success"] and result["native_move_requests"] == 1
    assert result["original_action"]["acknowledgement"] is None
    assert result["recovery_state"]["attempts"] == (1 if crash == "none" else 2)
    assert result["recovery_state"]["retries"] == (phase == "before_apply")


def test_repeated_process_death_consumes_attempts_until_a_new_process_stops(
    tmp_path: Path,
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
                run_id=f"repeat-kill:{uuid4().hex}",
                target_id=(await target.backend.status()).target_id,
                epoch=uuid4().hex,
                initial_png=initial,
                completed_png=completed,
                phase="dispatch",
            )
            processes = [await run_process(config, target, tmp_path / "dispatch")]
            for attempt in range(1, 6):
                resumed = config.model_copy(
                    update={
                        "phase": "recover",
                        "crash": "attempt",
                        "epoch": uuid4().hex,
                    }
                )
                processes.append(
                    await run_process(resumed, target, tmp_path / f"kill-{attempt}")
                )
                assert (
                    processes[-1].barrier == "attempt"
                    and processes[-1].returncode == -9
                )
                with config.journal() as journal:
                    state = journal.recovery.read()
                    assert state is not None and state.attempts == attempt
            final = await run_process(
                config.model_copy(update={"phase": "recover", "epoch": uuid4().hex}),
                target,
                tmp_path / "exhausted",
            )
            assert final.returncode == 0 and final.result is not None
            assert (
                final.result["disposition"] == "exhausted"
                and final.result["attempts"] == 5
            )
            assert final.input_requests == 0 and final.result["unresolved"] == 1
            assert len({p.pid for p in (*processes, final)}) == 7
            assert (await target._session.snapshot()).last_pointer is None

    asyncio.run(scenario())
