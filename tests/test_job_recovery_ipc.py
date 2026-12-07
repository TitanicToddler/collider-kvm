"""R1/R3/R4 real Unix/MCP clients, with explicitly synthetic liveness."""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import pytest

from collider_kvm.backends.mock import MockTarget
from collider_kvm.control import ControlError
from collider_kvm.interfaces.local import LocalServer, call
from collider_kvm.runtime.job import Command
from tests.agent_helpers import decision, invoke, job, settled
from tests.test_agent_interfaces import finish, mcp
from tests.test_job_control_regressions import (
    POLICY,
    EffectThenWait,
    LostAck,
    RecoveryProvider,
    until,
)


class ReconnectGate(LostAck):
    def __init__(self) -> None:
        super().__init__(MockTarget())
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.native: asyncio.Task[None] | None = None
        self.cancelled_control: tuple[str, int, str | None] | None = None
        self.control: Callable[[], tuple[str, int, str | None]] = lambda: (
            "unknown",
            -1,
            None,
        )

    async def _reconnect(self, *, refresh_auth: bool = False) -> None:
        async def native() -> None:
            self.entered.set()
            await self.release.wait()
            await super(ReconnectGate, self)._reconnect(refresh_auth=refresh_auth)

        if self.native is None or self.native.done():
            self.native = asyncio.create_task(native())
        try:
            await asyncio.shield(self.native)
        except asyncio.CancelledError:
            self.cancelled_control = self.control()
            raise

    async def _input_idle(self) -> bool:
        return (
            self.native is None or self.native.done()
        ) and await super()._input_idle()


@pytest.mark.parametrize("boundary", ["reconnect", "assessment"])
@pytest.mark.parametrize("stop", ["pause", "eof", "mcp_cancel"])
def test_reconciliation_stop_revokes_before_cancel_and_preserves_late_work(
    tmp_path: Path, boundary: str, stop: str
) -> None:
    async def scenario(socket: Path) -> None:
        backend = ReconnectGate() if boundary == "reconnect" else LostAck(MockTarget())
        provider = RecoveryProvider(wait=boundary == "assessment")
        async with job(
            tmp_path / "run", backend=backend, provider=provider, policy=POLICY
        ) as service:
            server = LocalServer(service, socket)
            await server.start()
            pending: asyncio.Task[dict[str, object]] | None = None
            process: asyncio.subprocess.Process | None = None
            if isinstance(backend, ReconnectGate):
                backend.control = service.operator.ledger.state
            try:
                await invoke(service, "run", "start")
                await settled(service)
                original = service.journal.actions()[0]
                before = service.operator.ledger.state()
                if stop == "mcp_cancel":
                    process = await mcp(socket)
                    assert process.stdin is not None
                    process.stdin.write(
                        (
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": 2,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "resume",
                                        "arguments": {"request_id": "recover"},
                                    },
                                }
                            )
                            + "\n"
                        ).encode()
                    )
                    await process.stdin.drain()
                else:
                    pending = asyncio.create_task(
                        call(socket, Command(method="resume", request_id="recover"))
                    )
                event = (
                    backend.entered
                    if isinstance(backend, ReconnectGate)
                    else provider.entered
                )
                await asyncio.wait_for(event.wait(), 2)
                assert (await invoke(service, "observe", "busy"))[
                    "code"
                ] == "request_denied"
                if stop == "pause":
                    assert (await invoke(service, "pause", "pause"))[
                        "phase"
                    ] == "paused"
                elif stop == "eof":
                    assert pending is not None
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                else:
                    assert process is not None and process.stdin is not None
                    process.stdin.write(
                        b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":2}}\n'
                    )
                    await process.stdin.drain()
                await until(
                    lambda: (
                        service.operator.ledger.state()[0] == "paused"
                        and service._active is None
                    )
                )
                after = service.operator.ledger.state()
                assert after[1] > before[1] and after[2] == before[2]
                assert service.status()["recovery_required"] is True
                if isinstance(backend, ReconnectGate):
                    assert backend.cancelled_control == after
                    assert backend.native is not None and not backend.native.done()
                    with pytest.raises(ControlError, match="native work remains owned"):
                        await service.close()
                    service.journal._owner.check()
                    backend.release.set()
                    await backend.native
                else:
                    assert service.provider_pending
                    provider.release.set()
                    await until(lambda: not service.provider_pending)
                assert service.operator.ledger.state() == after
                assert (
                    service.journal.actions()[0] == original
                    and service.journal.unresolved()
                )
                result = await call(
                    socket, Command(method="resume", request_id="fresh")
                )
                assert result["phase"] == "model_complete"
                assert (
                    len(backend._target.received_keys) == 1
                    and service.journal.actions()[0] == original
                )
                service.store.validate()
            finally:
                provider.release.set()
                if isinstance(backend, ReconnectGate):
                    backend.release.set()
                    if backend.native is not None:
                        await backend.native
                if pending is not None:
                    await asyncio.gather(pending, return_exceptions=True)
                if process is not None:
                    await finish(process)
                await server.close()

    with TemporaryDirectory(prefix="ckvm-r3-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "s"))


@pytest.mark.parametrize("method", ["observe", "action", "run", "resume"])
def test_rejected_client_does_not_disable_manual_abandonment_and_recovery(
    tmp_path: Path, method: Literal["observe", "action", "run", "resume"]
) -> None:
    async def scenario(socket: Path) -> None:
        backend, provider = EffectThenWait(), RecoveryProvider()
        async with job(
            tmp_path / "run", backend=backend, provider=provider, policy=POLICY
        ) as service:
            server = LocalServer(service, socket)
            await server.start()
            try:
                view = await call(socket, Command(method="observe", request_id="view"))
                work = asyncio.create_task(
                    call(
                        socket,
                        Command(
                            method="action",
                            request_id="input",
                            proposal=decision().proposal,
                            observation_id=view["observation_id"],
                        ),
                    )
                )
                await backend.entered.wait()
                extra = (
                    {"proposal": decision().proposal, "observation_id": "old"}
                    if method == "action"
                    else {}
                )
                denied = await call(
                    socket,
                    Command.model_validate(
                        {"method": method, "request_id": "denied", **extra}
                    ),
                )
                assert (
                    denied["code"] == "request_denied"
                    and service.status()["phase"] == "working"
                )
                epoch = service.operator.ledger.state()[1]
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await until(
                    lambda: (
                        service._active is None
                        and service.operator.ledger.state()[0] == "paused"
                    )
                )
                assert service.operator.ledger.state()[1] > epoch
                original = service.journal.actions()[0]
                assert (
                    await call(
                        socket,
                        Command(
                            method="action",
                            request_id="input",
                            proposal=decision().proposal,
                            observation_id=view["observation_id"],
                        ),
                    )
                )["code"] == "request_incomplete"
                assert (
                    await call(socket, Command(method="resume", request_id="recover"))
                )["phase"] == "model_complete"
                assert (
                    service.journal.actions()[0] == original
                    and len(backend._target.received_keys) == 1
                )
            finally:
                await server.close()

    with TemporaryDirectory(prefix="ckvm-r1-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "s"))


def test_own_pause_recovers_in_a_different_owner_process(tmp_path: Path) -> None:
    async def scenario(socket: Path) -> None:
        import sys
        from uuid import uuid4

        from collider_kvm.contracts import Action, Observation
        from collider_kvm.simulator.controller import FRAME_LIMIT, Envelope
        from tests.test_recovery import VerifiedTestBackend

        backend = VerifiedTestBackend(MockTarget())
        path = tmp_path / "process.sqlite"
        processes: list[dict[str, object]] = []
        for method in ("run", "resume"):
            epoch = uuid4().hex
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-u",
                "-c",
                "from pytest_socket import disable_socket; disable_socket(allow_unix_socket=True); from tests.job_pause_worker import main; main()",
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
            process.stdin.write(
                (
                    json.dumps(
                        {
                            "epoch": epoch,
                            "path": str(path),
                            "socket": str(socket),
                            "target_id": backend._target_id,
                            "method": method,
                        }
                    )
                    + "\n"
                ).encode()
            )
            await process.stdin.drain()
            status: dict[str, object] = {}
            last = 0
            try:
                while True:
                    raw = await asyncio.wait_for(process.stdout.readline(), 5)
                    assert raw, (await process.stderr.read()).decode()
                    message = Envelope.model_validate_json(raw)
                    assert message.epoch == epoch and message.request_id == last + 1
                    last = message.request_id
                    if message.method == "ready":
                        assert message.payload == "ip-sockets-blocked"
                        continue
                    if message.method == "done":
                        status = json.loads(message.payload)
                        break
                    if message.method == "send":
                        assert (
                            method == "run"
                        )  # Resume must never replay applied input.
                        await backend.send(Action.model_validate_json(message.payload))
                        # Pause RPC revokes the epoch while native input/ACK delivery
                        # is outstanding. Only then release the correlated reply.
                        paused = await call(
                            socket, Command(method="pause", request_id="pause")
                        )
                        assert (
                            paused["control_mode"] == "paused"
                            and paused["input_quarantined"] is True
                        )
                        reply = "lost reply"
                        response: Literal["reply", "error"] = "error"
                    else:
                        response = "reply"
                        if message.method == "status":
                            reply = (await backend.status()).model_dump_json()
                        elif message.method == "observe":
                            reply = (await backend.observe()).model_dump_json()
                        elif message.method == "input_idle":
                            reply = json.dumps(await backend._input_idle())
                        elif message.method == "reconnect":
                            await backend._reconnect()
                            reply = "null"
                        elif message.method == "recovery_guard":
                            reply = json.dumps(
                                await backend._recovery_guard(
                                    Observation.model_validate_json(message.payload)
                                )
                            )
                        else:
                            raise AssertionError(message.method)
                    process.stdin.write(
                        (
                            Envelope(
                                epoch=epoch,
                                request_id=last,
                                method=response,
                                payload=reply,
                            ).model_dump_json()
                            + "\n"
                        ).encode()
                    )
                    await process.stdin.drain()
                await asyncio.wait_for(process.wait(), 5)
                diagnostics = (await process.stderr.read()).decode()
                assert process.returncode == 0 and not diagnostics, diagnostics
                processes.append(
                    {
                        "pid": process.pid,
                        "phase": status["phase"],
                        "usage": status["usage"],
                        "guarded": True,
                    }
                )
                assert status["phase"] == (
                    "paused" if method == "run" else "model_complete"
                )
                if method == "run":
                    from collider_kvm.journal import Journal
                    from tests.journal_helpers import journal_task

                    with Journal(
                        path,
                        run_id=f"job:{path}",
                        target_id=backend._target_id,
                        task_version="1",
                        task=journal_task(
                            max_actions=10,
                            max_model_calls=20,
                            max_model_tokens=1000,
                            max_cost_usd=0.01,
                        ),
                    ) as journal:
                        original = journal.actions()[0]
                        assert (
                            original.acknowledgement is not None
                            and original.acknowledgement.status == "uncertain"
                        )
                else:
                    with Journal(
                        path,
                        run_id=f"job:{path}",
                        target_id=backend._target_id,
                        task_version="1",
                        task=journal_task(
                            max_actions=10,
                            max_model_calls=20,
                            max_model_tokens=1000,
                            max_cost_usd=0.01,
                        ),
                    ) as journal:
                        assert (
                            journal.actions()[0] == original
                            and not journal.unresolved()
                        )
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
                process.stdin.close()
        assert (
            processes[0]["pid"] != processes[1]["pid"]
            and len(backend._target.received_keys) == 1
        )
        (tmp_path / "process-reopen-evidence.json").write_text(
            json.dumps(
                {
                    "processes": processes,
                    "original_ack_unchanged": True,
                    "input_count": 1,
                },
                indent=2,
            )
            + "\n"
        )

    with TemporaryDirectory(prefix="ckvm-r4-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "s"))
