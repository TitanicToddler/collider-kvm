"""Guard-first killable owner for the own-pause process-reopen regression."""

from pytest_socket import SocketBlockedError, disable_socket

disable_socket(allow_unix_socket=True)

import socket  # noqa: E402
import warnings  # noqa: E402

with warnings.catch_warnings(record=True):
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.socket(family)
        except SocketBlockedError:
            pass
        else:
            raise AssertionError("IP guard absent")

import asyncio  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from collider_kvm.interfaces.local import LocalServer  # noqa: E402
from collider_kvm.journal import Journal  # noqa: E402
from collider_kvm.runtime.job import Command, JobService  # noqa: E402
from collider_kvm.simulator.controller import FRAME_LIMIT, _PipeBackend  # noqa: E402
from tests.journal_helpers import journal_task  # noqa: E402
from tests.runtime_helpers import fixture_operator  # noqa: E402
from tests.test_job_control_regressions import POLICY, RecoveryProvider  # noqa: E402


async def worker() -> None:
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        config = json.loads(await reader.readline())
        backend = _PipeBackend(config["epoch"], reader)
        path = Path(config["path"])
        with Journal(
            path,
            run_id=f"job:{path}",
            target_id=config["target_id"],
            task_version="1",
            task=journal_task(
                max_actions=10,
                max_model_calls=20,
                max_model_tokens=1000,
                max_cost_usd=0.01,
            ),
        ) as journal:
            service = JobService(
                journal,
                backend,
                fixture_operator(config["target_id"]),
                RecoveryProvider(),
                max_steps=10,
                recovery_policy=POLICY,
            )
            server = LocalServer(service, Path(config["socket"]))
            await server.start()
            backend._emit("ready", "ip-sockets-blocked")
            try:
                await service.command(
                    Command(method=config["method"], request_id=config["method"])
                )
                if service._task is not None:
                    await asyncio.gather(service._task, return_exceptions=True)
            finally:
                await server.close()
                await service.close()
            backend._emit("done", json.dumps(service.status()))
    finally:
        transport.close()


def main() -> None:
    asyncio.run(worker())
