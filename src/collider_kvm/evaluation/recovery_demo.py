"""Executable deterministic process-restart/outage demo with an OFFLINE FAKE policy.

The parent retains Chromium and independent fixture truth. A genuinely restarted
child owns Journal, recovery, control and image-only policies over bounded pipes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import socket
import sqlite3
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from collider_kvm.contracts import Action, Observation, PointerMove
from collider_kvm.contracts.base import ContractModel
from collider_kvm.control import OperatorContext, TargetLedger
from collider_kvm.evaluation.recovery_policy import (
    ImageTemplateAssessor,
    PointerModel,
    calibrate,
    pointer_task,
)
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.journal.recovery import RecoveryPolicy, RecoveryStore
from collider_kvm.runtime.durable import DurableExecutor
from collider_kvm.simulator.controller import (
    FRAME_LIMIT,
    Envelope,
    ReconnectRequest,
    _PipeBackend,
)
from collider_kvm.simulator.faults import (
    FaultEvent,
    FaultHarness,
    FaultSchedule,
    open_fault_simulator,
)

CrashStage = Literal[
    "none",
    "attempt",
    "decision",
    "target_commit",
    "continuation_reserved",
    "prepared",
    "before_retry_send",
    "retry_ack",
]


class DemoStart(ContractModel):
    path: str
    run_id: str
    target_id: str
    epoch: str
    initial_png: bytes
    completed_png: bytes
    phase: Literal["dispatch", "recover"]
    crash: CrashStage = "none"
    max_retries: int = Field(default=1, ge=0, le=5)

    def journal(self) -> Journal:
        return Journal(
            Path(self.path),
            run_id=self.run_id,
            target_id=self.target_id,
            task_version="1",
            task=pointer_task(),
            retain_images=True,
        )


def _barrier(stage: str) -> None:
    print(json.dumps({"barrier": stage}), flush=True)
    while True:
        signal.pause()


async def _worker() -> None:
    # The exec prefix installs this guard before importing the application.
    import pytest
    from pytest_socket import SocketBlockedError

    with pytest.warns(UserWarning, match="A test tried to use socket.socket"):
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                with socket.socket(family, socket.SOCK_STREAM):
                    raise AssertionError("controller socket guard absent")
            except SocketBlockedError:
                pass
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        config = DemoStart.model_validate_json(await reader.readline())
        backend = _PipeBackend(config.epoch, reader)
        backend._emit("ready", "ip-sockets-blocked")
        operator = OperatorContext(
            target_id=config.target_id,
            phase="disposable pointer fixture",
            resource="synthetic viewport",
            nondestructive=True,
        )
        if config.crash == "continuation_reserved":
            reserve = RecoveryStore.reserve_continuation

            def intercepted_reservation(self: RecoveryStore, action_id: str) -> None:
                owed = self.continuation()
                reserve(self, action_id)
                if owed is not None:
                    _barrier("continuation_reserved")

            RecoveryStore.reserve_continuation = intercepted_reservation  # type: ignore[method-assign]
        if config.crash == "prepared":
            prepare = DurableExecutor.prepare_step

            async def intercepted_preparation(self: DurableExecutor, **kwargs: Any):  # type: ignore[no-untyped-def]
                prepared = await prepare(self, **kwargs)
                _barrier("prepared")
                return prepared

            DurableExecutor.prepare_step = intercepted_preparation  # type: ignore[method-assign]
        if config.crash == "before_retry_send":
            intent = Journal.begin_action

            def intercepted_intent(self: Journal, action: Action) -> None:
                intent(self, action)
                if action.action_id.startswith("recovery-retry:"):
                    _barrier("before_retry_send")

            Journal.begin_action = intercepted_intent  # type: ignore[method-assign]
        if config.crash == "retry_ack":
            acknowledge = Journal.record_acknowledgement

            def intercepted_acknowledgement(self: Journal, ack: Any) -> None:
                acknowledge(self, ack)
                if ack.action_id.startswith("recovery-retry:"):
                    _barrier("retry_ack")

            Journal.record_acknowledgement = intercepted_acknowledgement  # type: ignore[method-assign]
        if config.crash == "attempt":
            begin = RecoveryStore.begin_attempt

            def intercepted_attempt(self: RecoveryStore, marker: str | None):  # type: ignore[no-untyped-def]
                result = begin(self, marker)
                _barrier("attempt")
                return result

            RecoveryStore.begin_attempt = intercepted_attempt  # type: ignore[method-assign]
        if config.crash == "decision":
            decide = RecoveryStore.decision

            def intercepted_decision(self: RecoveryStore, **kwargs: Any):  # type: ignore[no-untyped-def]
                result = decide(self, **kwargs)
                _barrier("decision")
                return result

            RecoveryStore.decision = intercepted_decision  # type: ignore[method-assign]
        if config.crash == "target_commit":
            commit = TargetLedger.commit_reconciliation

            def intercepted_commit(self: TargetLedger, **kwargs: Any) -> None:
                commit(self, **kwargs)
                _barrier("target_commit")

            TargetLedger.commit_reconciliation = intercepted_commit  # type: ignore[method-assign]
        with config.journal() as journal:
            executor = DurableExecutor(journal, backend, operator=operator)
            if config.phase == "dispatch":
                journal.checkpoint(
                    '{"visible_goal":"hover left setting button"}',
                    expected_revision=journal.state().revision,
                )
                await executor.step(
                    model=PointerModel(), action_id="original", model_bound=Resources()
                )
                raise AssertionError(
                    "parent must kill the initial child before ACK delivery"
                )
            original = journal.actions()[0].action
            if not isinstance(original.operation, PointerMove):
                raise AssertionError(
                    "demo repeat permission is only for a nondestructive pointer move"
                )
            result = await executor.recover_and_continue(
                assessor=ImageTemplateAssessor(
                    config.initial_png, config.completed_png
                ),
                policy=RecoveryPolicy(
                    max_retries=config.max_retries,
                    base_backoff_seconds=0.01,
                    refresh_auth=True,
                    allow_observed_completion=True,
                    repeatable_operations=(original.operation,),
                ),
                model_bound=Resources(),
                retry_model=PointerModel(),
                retry_bound=Resources(),
            )
            recovery = journal.recovery.read()
            assert recovery is not None
            backend._emit(
                "done",
                json.dumps(
                    {
                        "disposition": result.disposition,
                        "reason": result.reason,
                        "attempts": recovery.attempts,
                        "retries": recovery.retries,
                        "unresolved": len(journal.unresolved()),
                        "usage": journal.state().usage.model_dump(mode="json"),
                        "progress_json": journal.state().checkpoint.progress_json,
                        "frame_generation": result.observation.connection_generation
                        if result.observation
                        else None,
                        "retry_action_id": result.retry.action.action_id
                        if result.retry
                        else None,
                    }
                ),
            )
    finally:
        transport.close()


def worker_main() -> None:
    asyncio.run(_worker())


@dataclass(frozen=True)
class ProcessResult:
    pid: int
    returncode: int
    guarded: bool
    barrier: str | None
    result: dict[str, Any] | None
    input_requests: int


async def run_process(
    config: DemoStart, target: FaultHarness, output: Path, *, job_worker: bool = False
) -> ProcessResult:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        "from pytest_socket import disable_socket; disable_socket(allow_unix_socket=True); "
        + (
            "from collider_kvm.evaluation.agent_demo import worker_main; worker_main()"
            if job_worker
            else "from collider_kvm.evaluation.recovery_demo import worker_main; worker_main()"
        ),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=FRAME_LIMIT,
    )
    assert (
        process.stdin is not None
        and process.stdout is not None
        and process.stderr is not None
    )
    output.mkdir(parents=True, exist_ok=True)
    diagnostics = bytearray()

    async def drain() -> None:
        assert process.stderr is not None
        while chunk := await process.stderr.read(4096):
            diagnostics.extend(chunk)
            del diagnostics[:-65536]

    draining = asyncio.create_task(drain())
    guarded, requests, last = False, 0, 0
    barrier: str | None = None
    result: dict[str, Any] | None = None
    try:
        process.stdin.write((config.model_dump_json() + "\n").encode())
        await process.stdin.drain()
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), 20)
            if not line:
                break
            data = json.loads(line)
            if "barrier" in data:
                barrier = str(data["barrier"])
                process.kill()
                break
            message = Envelope.model_validate(data)
            if message.epoch != config.epoch or message.request_id != last + 1:
                raise AssertionError("demo IPC epoch/correlation mismatch")
            last = message.request_id
            if message.method == "ready":
                guarded = message.payload == "ip-sockets-blocked"
                assert guarded
                continue
            assert guarded
            if message.method == "done":
                result = json.loads(message.payload)
                break
            try:
                if message.method == "status":
                    reply = (await target.backend.status()).model_dump_json()
                elif message.method == "observe":
                    reply = (await target.backend.observe()).model_dump_json()
                elif message.method == "reconnect":
                    request = ReconnectRequest.model_validate_json(message.payload)
                    await target.backend._reconnect(refresh_auth=request.refresh_auth)
                    reply = "null"
                elif message.method == "recovery_guard":
                    reply = json.dumps(
                        await target.backend._recovery_guard(
                            Observation.model_validate_json(message.payload)
                        )
                    )
                elif message.method == "input_idle":
                    reply = json.dumps(await target.backend._input_idle())
                elif message.method == "send":
                    action = Action.model_validate_json(message.payload)
                    with sqlite3.connect(config.path) as reader:
                        row = reader.execute(
                            "SELECT intent_json,ack_json FROM actions WHERE id=?",
                            (action.action_id,),
                        ).fetchone()
                        assert (
                            row is not None
                            and Action.model_validate_json(row[0]) == action
                            and row[1] is None
                        )
                    reply = (await target.backend.send(action)).model_dump_json()
                    requests += 1
                    if config.phase == "dispatch":
                        barrier = "effect_or_nonapplication_before_ack_delivery"
                        process.kill()
                        break
                else:
                    raise AssertionError(f"unexpected demo request {message.method}")
                method: Literal["reply", "error"] = "reply"
            except Exception as error:
                (output / "parent-backend-errors.log").open("a").write(
                    f"{type(error).__name__}: {error}\n"
                )
                reply, method = "backend unavailable", "error"
            process.stdin.write(
                (
                    Envelope(
                        epoch=config.epoch,
                        request_id=message.request_id,
                        method=method,
                        payload=reply,
                    ).model_dump_json()
                    + "\n"
                ).encode()
            )
            await process.stdin.drain()
        await asyncio.wait_for(process.wait(), 5)
        await draining
        report = ProcessResult(
            process.pid, process.returncode or 0, guarded, barrier, result, requests
        )
        (output / "process.json").write_text(
            json.dumps(asdict(report), indent=2) + "\n"
        )
        if diagnostics:
            raise AssertionError(diagnostics.decode(errors="replace"))
        return report
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await draining
        (output / "stderr.log").write_bytes(diagnostics)
        process.stdin.close()


async def run_demo(
    output: Path,
    *,
    phase: Literal["before_apply", "after_apply"] = "after_apply",
    reconciliation_crash: CrashStage = "none",
) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=True)
    initial, completed = await calibrate()
    (output / "initial.png").write_bytes(initial)
    (output / "completed.png").write_bytes(completed)
    schedule = FaultSchedule(
        seed=0,
        events=(
            FaultEvent(event_id="outage", kind="disconnect", phase=phase, occurrence=1),
        ),
    )
    async with open_fault_simulator(schedule) as target:
        identity = (await target.backend.status()).target_id
        config = DemoStart(
            path=str((output / "run.sqlite").resolve()),
            run_id=f"recovery-demo:{uuid4().hex}",
            target_id=identity,
            epoch=uuid4().hex,
            initial_png=initial,
            completed_png=completed,
            phase="dispatch",
        )
        moves: list[tuple[float, float]] = []
        original_move = target._session.page.mouse.move

        async def record_move(x: float, y: float, **kwargs: Any) -> None:
            moves.append((x, y))
            await original_move(x, y, **kwargs)

        target._session.page.mouse.move = record_move  # type: ignore[method-assign]
        processes = [await run_process(config, target, output / "dispatch")]
        assert processes[0].returncode == -9
        with config.journal() as journal:
            original = journal.actions()[0]
            checkpoint = journal.state().checkpoint.progress_json
            assert original.acknowledgement is None
        resumed = config.model_copy(
            update={
                "phase": "recover",
                "epoch": uuid4().hex,
                "crash": reconciliation_crash,
            }
        )
        if reconciliation_crash != "none":
            processes.append(
                await run_process(resumed, target, output / "reconciliation-crash")
            )
            assert processes[-1].returncode == -9
            resumed = resumed.model_copy(update={"crash": "none", "epoch": uuid4().hex})
        processes.append(await run_process(resumed, target, output / "resumed"))
        assert processes[-1].returncode == 0 and processes[-1].result is not None
        assert len({process.pid for process in processes}) == len(processes)
        with config.journal() as journal:
            assert journal.actions()[0] == original
            assert journal.state().checkpoint.progress_json == checkpoint
            assert journal.unresolved() == ()
            recovery = journal.recovery.read()
            assert recovery is not None
            private = await target._session.snapshot()
            assert private.last_pointer is not None
            assert (private.last_pointer.x, private.last_pointer.y) == (161, 337)
            assert private.counter == 0 and private.enabled is False and len(moves) == 1
            report = {
                "policy": "offline-fake-public-image-templates",
                "phase": phase,
                "reconciliation_crash": reconciliation_crash,
                "processes": [asdict(p) for p in processes],
                "same_target_survived": True,
                "native_move_requests": len(moves),
                "independent_oracle": private.model_dump(mode="json"),
                "original_action": original.model_dump(mode="json"),
                "recovery_state": recovery.model_dump(mode="json"),
                "usage": journal.state().usage.model_dump(mode="json"),
                "success": True,
            }
            (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
            return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("artifacts") / f"recovery-demo-{uuid4().hex}",
    )
    parser.add_argument(
        "--phase", choices=("before_apply", "after_apply"), default="after_apply"
    )
    parser.add_argument(
        "--crash",
        choices=("none", "attempt", "decision", "target_commit"),
        default="decision",
    )
    arguments = parser.parse_args()
    result = asyncio.run(
        run_demo(
            arguments.output,
            phase=arguments.phase,
            reconciliation_crash=arguments.crash,
        )
    )
    print(
        json.dumps(
            {
                "success": result["success"],
                "policy": result["policy"],
                "evidence": str(arguments.output.resolve()),
                "processes": len(result["processes"]),
            }
        )
    )
    return 0
