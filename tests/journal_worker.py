"""Killable test-only executor, imported by an explicit guard-first exec prefix."""

import asyncio
import json
import signal
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Literal

import pytest
from pytest_socket import SocketBlockedError

from collider_kvm.agent.mock import MockModel
from collider_kvm.contracts import Acknowledgement, Action, AgentTask
from collider_kvm.contracts.base import ContractModel
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.simulator.controller import FRAME_LIMIT, _PipeBackend
from tests.runtime_helpers import FixtureExecutor as DurableExecutor


class WorkerConfig(ContractModel):
    path: str
    run_id: str
    target_id: str
    task_version: str = "fixture-1"
    task: AgentTask
    retain_images: bool = True
    phase: Literal[
        "before_dispatch",
        "after_effect",
        "after_ack_receipt",
        "after_ack_commit",
        "checkpoint",
        "reserve_committed",
        "reserve_transaction",
        "owner",
        "initialize",
        "migrate",
        "migrate_jobs",
    ]

    def open(self) -> Journal:
        return Journal(
            Path(self.path),
            run_id=self.run_id,
            target_id=self.target_id,
            task_version=self.task_version,
            task=self.task,
            retain_images=self.retain_images,
        )


def barrier(name: str, *, ack: Acknowledgement | None = None) -> None:
    print(
        json.dumps(
            {"barrier": name, "ack_json": ack.model_dump_json() if ack else None}
        ),
        flush=True,
    )
    while True:
        signal.pause()  # Actual SIGKILL only; stdin is nonblocking under asyncio.


async def worker() -> None:
    with pytest.warns(
        UserWarning, match="A test tried to use socket.socket"
    ) as blocked:
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                with socket.socket(family, socket.SOCK_STREAM):
                    raise AssertionError("IP socket guard absent")
            except SocketBlockedError:
                pass
    assert len(blocked) == 2
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        config = WorkerConfig.model_validate_json(await reader.readline())
        backend = _PipeBackend("journal-test", reader)
        backend._emit("ready", "ip-sockets-blocked")
        if config.phase in {"initialize", "migrate", "migrate_jobs"}:
            connect = sqlite3.connect

            def intercepted_connect(
                *args: object, **kwargs: object
            ) -> sqlite3.Connection:
                connection = connect(config.path, timeout=0, isolation_level=None)

                def trace(statement: str) -> None:
                    if config.phase == "initialize" and statement.startswith(
                        "INSERT INTO events"
                    ):
                        barrier("initialize")
                    if config.phase == "migrate" and statement.startswith(
                        "CREATE TABLE resolutions"
                    ):
                        barrier("migrate")
                    if config.phase == "migrate_jobs" and statement.startswith(
                        "CREATE TABLE commands"
                    ):
                        barrier("migrate_jobs")

                connection.set_trace_callback(trace)
                return connection

            sqlite3.connect = intercepted_connect  # type: ignore[assignment]
        with config.open() as journal:
            if config.phase == "owner":
                barrier("owner")
            if config.phase == "checkpoint":
                prior = journal._read()
                journal._db.create_function(
                    "checkpoint_barrier", 0, lambda: barrier("checkpoint")
                )
                journal._db.execute(
                    "CREATE TEMP TRIGGER stop_checkpoint AFTER UPDATE OF state_json ON runs BEGIN SELECT checkpoint_barrier(); END"
                )
                journal.checkpoint(
                    '{"new":"must roll back"}', expected_revision=prior.revision
                )
            if config.phase in {"reserve_transaction", "reserve_committed"}:
                if config.phase == "reserve_transaction":
                    journal._db.create_function(
                        "reservation_barrier", 0, lambda: barrier("reserve_transaction")
                    )
                    journal._db.execute(
                        "CREATE TEMP TRIGGER stop_reservation AFTER INSERT ON reservations BEGIN SELECT reservation_barrier(); END"
                    )
                journal.reserve_model(
                    "external-call",
                    Resources(model_calls=1, model_tokens=50, cost_microusd=200),
                )
                barrier("reserve_committed")
            begin, acknowledge = journal.begin_action, journal.record_acknowledgement

            def intent(action: Action) -> None:
                begin(action)
                if config.phase == "before_dispatch":
                    barrier("before_dispatch")

            def record_ack(ack: Acknowledgement) -> None:
                if config.phase == "after_ack_receipt":
                    barrier("after_ack_receipt", ack=ack)
                acknowledge(ack)
                if config.phase == "after_ack_commit":
                    barrier("after_ack_commit", ack=ack)

            journal.begin_action = intent  # type: ignore[method-assign]
            journal.record_acknowledgement = record_ack  # type: ignore[method-assign]
            await DurableExecutor(journal, backend).step(
                model=MockModel(), action_id="native-input", model_bound=Resources()
            )
            raise AssertionError("crash worker unexpectedly completed")
    finally:
        transport.close()


def worker_main() -> None:
    asyncio.run(worker())
