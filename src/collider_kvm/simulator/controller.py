"""Test/evaluator scripted controller, genuinely isolated in a killable process.

The parent target host retains Chromium; the child owns execute_step and policy.
This is bounded stdio IPC for fault tests, not a durable executor or MCP server.
"""

import asyncio
import json
import os
import sys
from typing import Literal
from uuid import uuid4

from pydantic import Field, field_validator

from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionProposal,
    AgentTask,
    BackendStatus,
    Observation,
)
from collider_kvm.contracts.base import ContractModel, NonEmptyStr
from collider_kvm.control import OperatorContext
from collider_kvm.runtime import execute_step
from collider_kvm.simulator import session as session_module
from collider_kvm.simulator.faults import FaultHarness

FRAME_LIMIT = 4 * 1024 * 1024
RPC_TIMEOUT_SECONDS = 10.0


class Envelope(ContractModel):
    version: Literal[1] = 1
    epoch: NonEmptyStr
    request_id: int = Field(ge=0)
    method: Literal[
        "start",
        "ready",
        "status",
        "observe",
        "send",
        "reply",
        "error",
        "step",
        "done",
        "input_idle",
        "reconnect",
        "recovery_guard",
    ]
    payload: str = Field(default="", max_length=FRAME_LIMIT // 2)

    @field_validator("version", mode="before")
    @classmethod
    def strict_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("unsupported controller protocol version")
        return value


class ControllerStart(ContractModel):
    task: AgentTask
    proposals: tuple[ActionProposal, ...] = Field(min_length=1, max_length=100)


class ReconnectRequest(ContractModel):
    refresh_auth: bool = False


class ControllerResult(ContractModel):
    pid: int
    epoch: NonEmptyStr
    returncode: int
    socket_guard_verified: bool
    acknowledgements: tuple[Acknowledgement, ...]
    completed: bool
    diagnostics: str


class ControllerProtocolError(RuntimeError):
    pass


def _decode(line: bytes, *, epoch: str) -> Envelope:
    if not line or len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
        raise ControllerProtocolError("controller frame unavailable or exceeds limit")
    envelope = Envelope.model_validate_json(line)
    if envelope.epoch != epoch:
        raise ControllerProtocolError("controller epoch mismatch")
    return envelope


async def run_controller(
    harness: FaultHarness, task: AgentTask, proposals: tuple[ActionProposal, ...]
) -> ControllerResult:
    """Run one fresh policy process; never replay or restart it automatically.

    Call again explicitly after evaluator reconnect for a new process. The same
    live parent target survives. pytest-socket is a required evaluator dependency
    and is activated before importing any application code in the child.
    """
    if harness.engine._controller_lock.locked():
        raise ControllerProtocolError("a controller is already active for this target")
    async with harness.engine._controller_lock:
        return await _run_controller(harness, task, proposals)


async def _run_controller(
    harness: FaultHarness, task: AgentTask, proposals: tuple[ActionProposal, ...]
) -> ControllerResult:
    start = ControllerStart(task=task, proposals=proposals)
    epoch = uuid4().hex
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        "from pytest_socket import disable_socket; "
        "disable_socket(allow_unix_socket=True); "
        "from collider_kvm.simulator.controller import worker_main; worker_main()",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=FRAME_LIMIT,
    )
    assert process.stdin is not None and process.stdout is not None
    assert process.stderr is not None
    harness.engine.controller = process
    acknowledgements: list[Acknowledgement] = []
    guarded = False
    completed = False
    last_request = 0
    diagnostic_bytes = bytearray()

    async def drain_stderr() -> None:
        # Drain without retaining arbitrary child diagnostics or blocking stdout.
        assert process.stderr is not None
        while chunk := await process.stderr.read(4096):
            diagnostic_bytes.extend(chunk)
            del diagnostic_bytes[:-16384]

    drain = asyncio.create_task(drain_stderr())
    try:
        process.stdin.write(
            (
                Envelope(
                    epoch=epoch,
                    request_id=0,
                    method="start",
                    payload=start.model_dump_json(),
                ).model_dump_json()
                + "\n"
            ).encode()
        )
        async with asyncio.timeout(RPC_TIMEOUT_SECONDS):
            await process.stdin.drain()
        while True:
            async with asyncio.timeout(RPC_TIMEOUT_SECONDS):
                line = await process.stdout.readline()
            if not line:
                break
            message = _decode(line, epoch=epoch)
            if message.request_id != last_request + 1:
                raise ControllerProtocolError("controller request order mismatch")
            last_request = message.request_id
            if message.method == "ready":
                guarded = message.payload == "ip-sockets-blocked"
                if not guarded:
                    raise ControllerProtocolError("controller socket guard unavailable")
                continue
            if not guarded:
                raise ControllerProtocolError("controller was not ready")
            if message.method == "step":
                acknowledgements.append(
                    Acknowledgement.model_validate_json(message.payload)
                )
                continue
            if message.method == "done":
                completed = True
                break
            try:
                limit = RPC_TIMEOUT_SECONDS
                sent = (
                    Action.model_validate_json(message.payload)
                    if message.method == "send"
                    else None
                )
                if sent is not None:
                    limit = sent.timeout_seconds
                async with asyncio.timeout(limit):
                    if message.method == "status":
                        result = (await harness.backend.status()).model_dump_json()
                    elif message.method == "observe":
                        result = (await harness.backend.observe()).model_dump_json()
                    elif message.method == "send" and sent is not None:
                        result = (await harness.backend.send(sent)).model_dump_json()
                    elif message.method == "input_idle":
                        result = json.dumps(await harness.backend._input_idle())
                    elif message.method == "reconnect":
                        await harness.backend._reconnect(
                            refresh_auth=ReconnectRequest.model_validate_json(
                                message.payload
                            ).refresh_auth
                        )
                        result = "null"
                    elif message.method == "recovery_guard":
                        result = json.dumps(
                            await harness.backend._recovery_guard(
                                Observation.model_validate_json(message.payload)
                            )
                        )
                    else:
                        raise ControllerProtocolError("unexpected controller request")
            except ControllerProtocolError:
                raise
            except Exception:
                # Do not serialize private native/fault exception details.
                result = "backend unavailable"
                method: Literal["reply", "error"] = "error"
            else:
                method = "reply"
            if process.returncode is not None:
                break  # The controller died before receiving this reply.
            process.stdin.write(
                (
                    Envelope(
                        epoch=epoch,
                        request_id=message.request_id,
                        method=method,
                        payload=result,
                    ).model_dump_json()
                    + "\n"
                ).encode()
            )
            async with asyncio.timeout(RPC_TIMEOUT_SECONDS):
                await process.stdin.drain()
        async with asyncio.timeout(RPC_TIMEOUT_SECONDS):
            returncode = await process.wait()
        await drain
        return ControllerResult(
            pid=process.pid,
            epoch=epoch,
            returncode=returncode,
            socket_guard_verified=guarded,
            acknowledgements=tuple(acknowledgements),
            completed=completed and returncode == 0,
            diagnostics=diagnostic_bytes.decode("utf-8", errors="replace"),
        )
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await drain
        process.stdin.close()
        harness.engine.controller = None


class _PipeBackend:
    """The child's only target access is this public-record stdio backend."""

    def __init__(self, epoch: str, reader: asyncio.StreamReader) -> None:
        self._epoch = epoch
        self._sequence = 0
        self._reader = reader
        self._failed = False

    def _emit(
        self,
        method: Literal[
            "ready",
            "status",
            "observe",
            "send",
            "step",
            "done",
            "input_idle",
            "reconnect",
            "recovery_guard",
        ],
        payload: str = "",
    ) -> int:
        self._sequence += 1
        print(
            Envelope(
                epoch=self._epoch,
                request_id=self._sequence,
                method=method,
                payload=payload,
            ).model_dump_json(),
            flush=True,
        )
        return self._sequence

    async def _rpc(
        self,
        method: Literal[
            "status", "observe", "send", "input_idle", "reconnect", "recovery_guard"
        ],
        payload: str = "",
        timeout_seconds: float = RPC_TIMEOUT_SECONDS,
    ) -> str:
        if self._failed:
            raise ControllerProtocolError("controller RPC correlation is unavailable")
        request = self._emit(method, payload)
        deadline = asyncio.get_running_loop().time() + timeout_seconds

        async def receive() -> Envelope:
            reply = _decode(await self._reader.readline(), epoch=self._epoch)
            if reply.request_id != request or reply.method not in {"reply", "error"}:
                raise ControllerProtocolError("controller response mismatch")
            return reply

        try:
            async with asyncio.timeout_at(deadline):
                reply = await receive()
        except asyncio.CancelledError:
            # StreamReader cancellation does not leave a blocking reader thread.
            # Drain this request's bounded reply before another RPC can begin.
            # This is IPC correlation cleanup, not native input reconciliation.
            try:
                async with asyncio.timeout_at(deadline):
                    await receive()
            except Exception as error:
                self._failed = True
                raise ControllerProtocolError(
                    "cancelled controller RPC did not drain"
                ) from error
            raise
        except (TimeoutError, ControllerProtocolError):
            self._failed = True
            raise
        if reply.method == "error":
            raise ConnectionError("backend unavailable")
        return reply.payload

    async def status(self) -> BackendStatus:
        return BackendStatus.model_validate_json(await self._rpc("status"))

    async def observe(self) -> Observation:
        return Observation.model_validate_json(await self._rpc("observe"))

    async def send(self, action: Action) -> Acknowledgement:
        return Acknowledgement.model_validate_json(
            await self._rpc(
                "send",
                action.model_dump_json(),
                timeout_seconds=action.timeout_seconds
                + session_module.CLEANUP_TIMEOUT_SECONDS
                + RPC_TIMEOUT_SECONDS,
            )
        )

    async def _input_idle(self) -> bool:
        return json.loads(await self._rpc("input_idle")) is True

    async def _reconnect(self, *, refresh_auth: bool = False) -> None:
        await self._rpc("reconnect", json.dumps({"refresh_auth": refresh_auth}))

    async def _recovery_guard(self, frame: Observation) -> bool:
        return (
            json.loads(await self._rpc("recovery_guard", frame.model_dump_json()))
            is True
        )


class _ScriptedModel:
    def __init__(self, proposal: ActionProposal) -> None:
        self._proposal = proposal

    async def propose(
        self, *, task: AgentTask, observation: Observation
    ) -> ActionProposal:
        return self._proposal


async def _worker() -> None:
    # Parent exec prefix activates pytest-socket before this module is imported.
    import socket

    from pytest_socket import SocketBlockedError

    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(family, socket.SOCK_STREAM):
                raise RuntimeError("controller IP sockets were not blocked")
        except SocketBlockedError:
            pass
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        await _worker_steps(reader)
    finally:
        transport.close()


async def _worker_steps(reader: asyncio.StreamReader) -> None:
    line = await reader.readline()
    initial = Envelope.model_validate_json(line)
    if initial.method != "start" or initial.request_id != 0:
        raise ControllerProtocolError("invalid controller start")
    start = ControllerStart.model_validate_json(initial.payload)
    backend = _PipeBackend(initial.epoch, reader)
    backend._emit("ready", "ip-sockets-blocked")
    for index, proposal in enumerate(start.proposals, 1):
        step = await execute_step(
            task=start.task,
            backend=backend,
            model=_ScriptedModel(proposal),
            run_id="scripted-controller",
            action_id=f"step-{index}",
            operator=OperatorContext(
                target_id=(await backend.status()).target_id,
                phase="fixture",
                resource="disposable simulator",
                nondestructive=True,
            ),
        )
        backend._emit("step", step.acknowledgement.model_dump_json())
    backend._emit("done", json.dumps({"pid": os.getpid()}))


def worker_main() -> None:
    asyncio.run(_worker())
