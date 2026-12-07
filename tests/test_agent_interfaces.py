"""Real CLI/MCP processes attach to the same bounded private host."""

import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from collider_kvm.agent.planning import json_object
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import Acknowledgement, Action
from collider_kvm.control import ControlError
from collider_kvm.interfaces.local import LocalServer, call
from collider_kvm.interfaces.mcp import PROTOCOL_VERSION, Bridge
from collider_kvm.runtime.job import Command
from tests.agent_helpers import decision, invoke, job

LAUNCHER = str(Path(__file__).parents[1] / "scripts/offline_agent.py")


async def client(socket: Path, *args: str) -> dict[str, Any]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        LAUNCHER,
        *args,
        "--socket",
        str(socket),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await asyncio.wait_for(process.communicate(), 10)
    assert not errors, errors.decode()
    return json_object(output)


async def rpc(
    process: asyncio.subprocess.Process,
    identifier: int,
    method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(
        (
            json.dumps(
                {"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}
            )
            + "\n"
        ).encode()
    )
    await process.stdin.drain()
    return json_object(await asyncio.wait_for(process.stdout.readline(), 5))


async def mcp(socket: Path) -> asyncio.subprocess.Process:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        LAUNCHER,
        "mcp",
        "--socket",
        str(socket),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    result = await rpc(
        process,
        1,
        "initialize",
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "offline-test", "version": "1"},
        },
    )
    assert result["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert process.stdin is not None
    process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    await process.stdin.drain()
    return process


async def finish(process: asyncio.subprocess.Process) -> None:
    assert process.stdin is not None
    process.stdin.close()
    _, errors = await asyncio.wait_for(process.communicate(), 5)
    assert process.returncode == 0 and not errors, errors.decode()


def test_cli_mcp_and_restarted_frontend_share_one_journal(tmp_path: Path) -> None:
    async def scenario(socket: Path) -> None:
        async with job(tmp_path / "run") as service:
            server = LocalServer(service, socket)
            await server.start()
            try:
                assert (await client(socket, "pause", "--request-id", "pause"))[
                    "phase"
                ] == "paused"
                first = await mcp(socket)
                tools = (await rpc(first, 2, "tools/list", {}))["result"]["tools"]
                assert {t["name"] for t in tools} == {
                    "run",
                    "status",
                    "pause",
                    "resume",
                    "cancel",
                    "observe",
                    "action",
                }
                assert all("approve" not in t["name"] for t in tools)
                result = await rpc(
                    first,
                    3,
                    "tools/call",
                    {"name": "status", "arguments": {"request_id": "status"}},
                )
                assert result["result"]["structuredContent"]["phase"] == "paused"
                await finish(first)
                second = await mcp(socket)
                assert second.pid != first.pid
                await rpc(
                    second,
                    2,
                    "tools/call",
                    {"name": "resume", "arguments": {"request_id": "resume"}},
                )
                await finish(second)
                assert service._task is not None
                await service._task
                assert (await client(socket, "status"))["phase"] == "model_complete"
                assert (
                    len(service.journal.actions()) == 1
                    and service.status()["steps"] == 2
                )
                service.store.validate()
            finally:
                await server.close()
            assert not socket.exists()

    with TemporaryDirectory(prefix="ckvm-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "host.sock"))


def test_actual_offline_host_process_cli_manual_action_and_duplicate(
    tmp_path: Path,
) -> None:
    async def scenario(socket: Path) -> None:
        config = tmp_path / "config.json"
        config.write_text(
            json.dumps({"run_id": f"host:{tmp_path}", "journal": str(tmp_path / "run")})
        )
        host = await asyncio.create_subprocess_exec(
            sys.executable,
            LAUNCHER,
            "host",
            "--socket",
            str(socket),
            "--config",
            str(config),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert host.stderr is not None
        try:
            assert b'"ready"' in await asyncio.wait_for(host.stderr.readline(), 5)
            view = await client(socket, "observe", "--request-id", "view")
            assert view["image_png"] and "success_oracle_ref" not in json.dumps(view)
            proposal = decision().proposal
            assert proposal is not None
            args = (
                "action",
                "--request-id",
                "input",
                "--observation-id",
                view["observation_id"],
                "--proposal",
                proposal.model_dump_json(),
            )
            first = await client(socket, *args)
            assert first == await client(socket, *args)
            assert first["acknowledgement"]["status"] == "applied"
            state = await client(socket, "status")
            assert state["usage"]["actions"] == state["steps"] == 1
        finally:
            host.terminate()
            output, errors = await asyncio.wait_for(host.communicate(), 5)
            assert host.returncode == 0 and not output and not errors, errors.decode()
        assert not socket.exists()

    with TemporaryDirectory(prefix="ckvm-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "host.sock"))


@pytest.mark.parametrize(
    "argument",
    [
        "approved",
        "phase",
        "model",
        "journal",
        "provider",
        "budget",
        "request_id_duplicate",
    ],
)
def test_mcp_rejects_authority_and_configuration_arguments(
    tmp_path: Path, argument: str
) -> None:
    async def scenario() -> None:
        bridge = Bridge(tmp_path / "unused.sock")
        with pytest.raises(ValueError):
            await bridge.request("tools/list", {})
        await bridge.request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {}},
        )
        bridge.initialized = True
        with pytest.raises((ValueError, ControlError)):
            await bridge.request(
                "tools/call",
                {
                    "name": "resume",
                    "arguments": {"request_id": "x", argument: "untrusted"},
                },
            )
        with pytest.raises(LookupError):
            await bridge.request("server/discover", {})

    asyncio.run(scenario())


def test_socket_privacy_and_no_overwrite(tmp_path: Path) -> None:
    async def scenario(socket: Path) -> None:
        async with job(tmp_path / "run") as service:
            server = LocalServer(service, socket)
            socket.write_text("do not remove")
            with pytest.raises(ControlError):
                await server.start()
            assert socket.read_text() == "do not remove"
            socket.unlink()
            os.chmod(socket.parent, 0o755)
            with pytest.raises(ControlError):
                await server.start()
            os.chmod(socket.parent, 0o700)
            await server.start()
            assert socket.stat().st_mode & 0o777 == 0o600
            await server.close()

    with TemporaryDirectory(prefix="ckvm-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "host.sock"))


def test_real_mcp_observe_and_cancellation_use_host_control(tmp_path: Path) -> None:
    async def scenario(socket: Path) -> None:
        class BlockedBackend(MockBackend):
            def __init__(self) -> None:
                super().__init__(MockTarget())
                self.entered = asyncio.Event()

            async def send(self, action: Action) -> Acknowledgement:
                self.entered.set()
                await asyncio.Event().wait()
                return await super().send(action)

        backend = BlockedBackend()
        async with job(tmp_path / "run", backend=backend) as service:
            server = LocalServer(service, socket)
            await server.start()
            process = await mcp(socket)
            try:
                observed = (
                    await rpc(
                        process,
                        2,
                        "tools/call",
                        {"name": "observe", "arguments": {"request_id": "view"}},
                    )
                )["result"]
                assert (
                    observed["content"][0]["type"] == "image"
                    and observed["content"][0]["mimeType"] == "image/png"
                )
                view = observed["structuredContent"]
                assert "image_png" not in view
                proposal = decision().proposal
                assert proposal is not None and process.stdin is not None
                process.stdin.write(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "action",
                                    "arguments": {
                                        "request_id": "input",
                                        "observation_id": view["observation_id"],
                                        "proposal": proposal.model_dump(mode="json"),
                                    },
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                await process.stdin.drain()
                await asyncio.wait_for(backend.entered.wait(), 2)
                process.stdin.write(
                    b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":3}}\n'
                )
                await process.stdin.drain()
                for _ in range(100):
                    if service.operator.ledger.state()[0] == "paused":
                        break
                    await asyncio.sleep(0.01)
                assert service.operator.ledger.state()[0] == "paused"
                assert service.operator.ledger.state()[2] is not None
                assert not backend._target.confirmed
            finally:
                await finish(process)
                await server.close()

    with TemporaryDirectory(prefix="ckvm-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "host.sock"))


def test_client_disconnect_revokes_epoch_before_manual_input_can_continue(
    tmp_path: Path,
) -> None:
    async def scenario(socket: Path) -> None:
        class BlockedBackend(MockBackend):
            def __init__(self) -> None:
                super().__init__(MockTarget())
                self.entered = asyncio.Event()

            async def send(self, action: Action) -> Acknowledgement:
                self.entered.set()
                await asyncio.Event().wait()
                return await super().send(action)

        backend = BlockedBackend()
        async with job(tmp_path / "run", backend=backend) as service:
            server = LocalServer(service, socket)
            await server.start()
            try:
                view = await call(socket, Command(method="observe", request_id="view"))
                request = asyncio.create_task(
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
                await asyncio.wait_for(backend.entered.wait(), 2)
                epoch = service.operator.ledger.state()[1]
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                for _ in range(100):
                    if (
                        service.operator.ledger.state()[1] != epoch
                        and not server.clients
                    ):
                        break
                    await asyncio.sleep(0.01)
                assert service.operator.ledger.state()[0] == "paused"
                assert service.operator.ledger.state()[1] > epoch
                assert service.operator.ledger.state()[2] is not None
                assert not backend._target.confirmed
                recovered = await invoke(service, "resume", "resume")
                # This ordinary mock has no verified recovery liveness. Enter
                # bounded reconciliation, retain the unresolved gate, no replay.
                assert recovered["phase"] in {"operator_required", "exhausted"}
                assert recovered["recovery_required"] is True
                assert service.operator.ledger.state()[2] is not None
                assert not backend._target.confirmed
                assert (
                    await invoke(
                        service,
                        "action",
                        "input",
                        proposal=decision().proposal,
                        observation_id=view["observation_id"],
                    )
                )["code"] == "request_incomplete"
            finally:
                await server.close()

    with TemporaryDirectory(prefix="ckvm-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "host.sock"))


@pytest.mark.parametrize(
    "raw",
    [
        b'[{"jsonrpc":"2.0"}]\n',
        b'{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}\n',
        b"x" * 65538 + b"\n",
        b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
    ],
)
def test_real_mcp_process_rejects_ambiguous_framing(tmp_path: Path, raw: bytes) -> None:
    async def scenario() -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            LAUNCHER,
            "mcp",
            "--socket",
            str(tmp_path / "unused"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, errors = await asyncio.wait_for(process.communicate(raw), 5)
        assert not errors and process.returncode == 0
        assert json_object(output)["error"]["code"] == -32600

    asyncio.run(scenario())
