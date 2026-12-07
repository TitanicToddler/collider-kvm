"""Actual SIGKILL boundaries with reopened SQLite and a surviving Chromium target."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from collider_kvm.contracts import Acknowledgement, Action
from collider_kvm.journal import SCHEMA_VERSION, Journal
from collider_kvm.journal.models import OwnershipError, PendingActionError
from collider_kvm.simulator import open_simulator
from collider_kvm.simulator.controller import FRAME_LIMIT, Envelope
from tests.journal_helpers import journal_task
from tests.journal_worker import WorkerConfig


def retain(path: Path, **record: Any) -> None:
    (path / "crash-evidence.json").write_text(json.dumps(record, indent=2) + "\n")


def configuration(
    tmp_path: Path, phase: Any, *, target_id: str | None = None
) -> WorkerConfig:
    return WorkerConfig(
        path=str(tmp_path / "journal.sqlite"),
        run_id=f"run:{uuid4().hex}",
        target_id=target_id or f"target:{uuid4().hex}",
        task=journal_task(),
        phase=phase,
    )


async def start(config: WorkerConfig) -> asyncio.subprocess.Process:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        "from pytest_socket import disable_socket; "
        "disable_socket(allow_unix_socket=True); "
        "from tests.journal_worker import worker_main; worker_main()",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=FRAME_LIMIT,
    )
    assert process.stdin is not None
    process.stdin.write((config.model_dump_json() + "\n").encode())
    await process.stdin.drain()
    return process


async def stop(process: asyncio.subprocess.Process) -> str:
    if process.returncode is None:
        process.kill()
    await asyncio.wait_for(process.wait(), timeout=5)
    assert process.returncode == -9
    assert process.stderr is not None
    diagnostics = (await process.stderr.read()).decode()
    if process.stdin is not None:
        process.stdin.close()
    assert diagnostics == "", diagnostics
    return diagnostics


async def read(process: asyncio.subprocess.Process) -> dict[str, Any]:
    assert process.stdout is not None and process.stderr is not None
    line = await asyncio.wait_for(process.stdout.readline(), timeout=10)
    if not line:
        raise AssertionError((await process.stderr.read()).decode())
    result: dict[str, Any] = json.loads(line)
    return result


async def wait_barrier(
    process: asyncio.subprocess.Process, name: str
) -> dict[str, Any]:
    ready = await read(process)
    assert ready["method"] == "ready" and ready["payload"] == "ip-sockets-blocked"
    marked = await read(process)
    assert marked["barrier"] == name
    return marked


@pytest.mark.parametrize(
    "phase",
    ["before_dispatch", "after_effect", "after_ack_receipt", "after_ack_commit"],
)
def test_native_action_crash_boundaries_preserve_durable_evidence_without_replay(
    tmp_path: Path, phase: str
) -> None:
    async def scenario() -> None:
        async with open_simulator(seed=0) as target:
            browser, page, context = (
                target._session.browser,
                target._session.page,
                target._session.context,
            )
            config = configuration(
                tmp_path, phase, target_id=(await target.backend.status()).target_id
            )
            process = await start(config)
            acknowledged = None
            native_dispatches = 0
            try:
                while True:
                    message = await read(process)
                    if "barrier" in message:
                        assert message["barrier"] == phase
                        acknowledged = message["ack_json"]
                        break
                    envelope = Envelope.model_validate(message)
                    if envelope.method == "ready":
                        assert envelope.payload == "ip-sockets-blocked"
                        continue
                    if envelope.method == "observe":
                        payload = (await target.backend.observe()).model_dump_json()
                    elif envelope.method == "send":
                        action = Action.model_validate_json(envelope.payload)
                        # Independent reader proves COMMIT preceded native I/O.
                        with sqlite3.connect(config.path) as reader:
                            intent, ack = reader.execute(
                                "SELECT intent_json,ack_json FROM actions"
                            ).fetchone()
                            assert (
                                Action.model_validate_json(intent) == action
                                and ack is None
                            )
                            state = json.loads(
                                reader.execute(
                                    "SELECT state_json FROM runs"
                                ).fetchone()[0]
                            )
                            assert state["usage"]["actions"] == 1
                        assert (await target.snapshot_state()).counter == 0
                        payload = (await target.backend.send(action)).model_dump_json()
                        native_dispatches += 1
                        if phase == "after_effect":
                            break  # Do not deliver the parent backend ACK.
                    else:
                        raise AssertionError(f"unexpected method {envelope.method}")
                    assert process.stdin is not None
                    reply = Envelope(
                        epoch=envelope.epoch,
                        request_id=envelope.request_id,
                        method="reply",
                        payload=payload,
                    )
                    process.stdin.write((reply.model_dump_json() + "\n").encode())
                    await process.stdin.drain()
            finally:
                await stop(process)
            assert native_dispatches == (phase != "before_dispatch")
            assert (await target.snapshot_state()).counter == (
                phase != "before_dispatch"
            )
            assert (
                target._session.browser is browser
                and target._session.page is page
                and target._session.context is context
            )
            assert not page.is_closed()
            with config.open() as resumed:
                (entry,) = resumed.actions()
                assert resumed.state().usage.actions == 1
                assert (
                    resumed.load_observation(entry.action.observation_id).target_id
                    == config.target_id
                )
                if phase == "after_ack_commit":
                    assert isinstance(acknowledged, str)
                    assert entry.acknowledgement == Acknowledgement.model_validate_json(
                        acknowledged
                    )
                    assert entry.acknowledgement.status == "accepted"
                    assert resumed.pending() == ()
                else:
                    assert entry.acknowledgement is None
                    assert resumed.pending() == (entry,)
                    with pytest.raises(PendingActionError):
                        resumed.ready()
                assert resumed._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                retain(
                    tmp_path,
                    phase=phase,
                    pid=process.pid,
                    returncode=process.returncode,
                    native_dispatches=native_dispatches,
                    private_target=(await target.snapshot_state()).model_dump(
                        mode="json"
                    ),
                    action=entry.model_dump(mode="json"),
                    run=resumed.state().model_dump(mode="json"),
                    same_browser_context_page=True,
                )
            assert (await target.snapshot_state()).counter == native_dispatches
            # A fresh run/DB and an ephemeral executor cannot escape the marker
            # left by a dead owner, including death after the ACK commit.
            from collider_kvm.agent.mock import MockModel
            from collider_kvm.control import TargetQuarantinedError
            from collider_kvm.journal.models import Resources
            from collider_kvm.runtime import execute_step
            from collider_kvm.runtime.durable import DurableExecutor
            from tests.runtime_helpers import fixture_operator

            operator = fixture_operator(config.target_id)
            marker = operator.ledger.state()[2]
            assert marker is not None
            with pytest.raises(TargetQuarantinedError):
                await execute_step(
                    task=config.task,
                    backend=target.backend,
                    model=MockModel(),
                    run_id="different-run",
                    action_id="new-input",
                    operator=operator,
                )
            with Journal(
                tmp_path / "different.sqlite",
                run_id="different-run",
                target_id=config.target_id,
                task_version=config.task_version,
                task=config.task,
            ) as different:
                with pytest.raises(TargetQuarantinedError):
                    await DurableExecutor(
                        different, target.backend, operator=operator
                    ).step(
                        model=MockModel(),
                        action_id="new-input",
                        model_bound=Resources(),
                    )
                assert different.state().usage.actions == 0
            assert (await target.snapshot_state()).counter == native_dispatches

    asyncio.run(scenario())


def test_kill_during_checkpoint_transaction_rolls_back_state_events_and_time(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        config = configuration(tmp_path, "checkpoint")
        with config.open() as journal:
            state = journal.state()
            journal.checkpoint('{"old":"committed"}', expected_revision=state.revision)
            prior = journal._read()
            events = journal._db.execute("SELECT count(*) FROM events").fetchone()[0]
        process = await start(config)
        try:
            await wait_barrier(process, "checkpoint")
            with sqlite3.connect(config.path) as reader:
                assert (
                    json.loads(
                        reader.execute("SELECT state_json FROM runs").fetchone()[0]
                    )["checkpoint"]["progress_json"]
                    == '{"old":"committed"}'
                )
        finally:
            await stop(process)
        with config.open() as resumed:
            assert resumed._read() == prior
            retain(
                tmp_path,
                phase="checkpoint_transaction",
                pid=process.pid,
                returncode=process.returncode,
                prior=prior.model_dump(mode="json"),
                reopened=resumed._read().model_dump(mode="json"),
                event_count=events,
            )
            assert (
                resumed._db.execute("SELECT count(*) FROM events").fetchone()[0]
                == events
            )
            assert resumed._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["reserve_transaction", "reserve_committed"])
def test_crashed_resource_reservations_are_atomic_and_unknown_spend_is_not_refunded(
    tmp_path: Path, phase: str
) -> None:
    async def scenario() -> None:
        config = configuration(tmp_path, phase)
        process = await start(config)
        try:
            await wait_barrier(process, phase)
        finally:
            await stop(process)
        with config.open() as resumed:
            count = int(phase == "reserve_committed")
            assert len(resumed.reservations()) == count
            assert resumed.state().usage.model_calls == count
            assert resumed.state().usage.model_tokens == 50 * count
            assert resumed.state().usage.cost_microusd == 200 * count
            if count:
                assert resumed.reservations()[0].actual is None
            assert resumed.actions() == ()
            retain(
                tmp_path,
                phase=phase,
                pid=process.pid,
                returncode=process.returncode,
                run=resumed.state().model_dump(mode="json"),
                reservations=[
                    item.model_dump(mode="json") for item in resumed.reservations()
                ],
            )

    asyncio.run(scenario())


def test_crashed_schema_initialization_can_be_reopened_without_partial_migration(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        config = configuration(tmp_path, "initialize")
        process = await start(config)
        try:
            await wait_barrier(process, "initialize")
        finally:
            await stop(process)
        with sqlite3.connect(config.path) as reader:
            assert reader.execute("PRAGMA user_version").fetchone()[0] == 0
            assert reader.execute("PRAGMA application_id").fetchone()[0] == 0
            assert reader.execute("SELECT name FROM sqlite_schema").fetchall() == []
        with config.open() as resumed:
            assert (
                resumed._db.execute("PRAGMA user_version").fetchone()[0]
                == SCHEMA_VERSION
            )
            assert resumed.state().usage.actions == 0 and resumed.actions() == ()
            assert resumed._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            retain(
                tmp_path,
                phase="schema_initialization",
                pid=process.pid,
                returncode=process.returncode,
                recovered_empty_version=0,
                initialized_version=SCHEMA_VERSION,
                run=resumed.state().model_dump(mode="json"),
            )

    asyncio.run(scenario())


def test_cross_process_ownership_is_global_across_db_paths_and_released_on_death(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        config = configuration(tmp_path, "owner")
        process = await start(config)
        try:
            await wait_barrier(process, "owner")
            for same in ("target", "run"):
                with pytest.raises(OwnershipError):
                    Journal(
                        tmp_path / f"other-{same}.sqlite",
                        run_id=config.run_id if same == "run" else "different",
                        target_id=config.target_id if same == "target" else "different",
                        task_version=config.task_version,
                        task=config.task,
                    )
            with pytest.raises(OwnershipError):
                config.open()
        finally:
            await stop(process)
        with config.open() as reacquired:
            assert reacquired.ready().run_id == config.run_id
            retain(
                tmp_path,
                phase="ownership",
                pid=process.pid,
                returncode=process.returncode,
                competing_process_exclusion=True,
                reacquired_after_death=True,
                run=reacquired.state().model_dump(mode="json"),
            )

    asyncio.run(scenario())
