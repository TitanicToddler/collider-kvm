import asyncio
import json
import socket
import struct
import zlib
from dataclasses import asdict

import pytest
from pytest_socket import SocketBlockedError

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    Action,
    ActionProposal,
    AgentTask,
    KeyPress,
    Observation,
)
from collider_kvm.evaluation import smoke


def test_smoke_is_repeatable_and_independently_verified() -> None:
    first = asyncio.run(smoke.run_smoke())
    second = asyncio.run(smoke.run_smoke())
    assert (
        asdict(first)
        == asdict(second)
        == {
            "success": True,
            "actions_dispatched": 1,
            "frame_changed": True,
            "backend": "mock",
            "model": "mock",
        }
    )


def test_incorrect_model_action_is_graded_as_failure() -> None:
    result = asyncio.run(smoke.run_smoke(key="ESC"))
    assert result.success is False
    assert result.actions_dispatched == 1
    assert result.frame_changed is False


def test_accepted_enter_without_target_effect_is_graded_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    targets: list[MockTarget] = []

    def accept_without_effect(target: MockTarget, key: str) -> None:
        target.received_keys.append(key)
        targets.append(target)

    monkeypatch.setattr(MockTarget, "press", accept_without_effect)
    result = asyncio.run(smoke.run_smoke())

    assert len(targets) == 1
    assert targets[0].received_keys == ["ENTER"]
    assert targets[0].confirmed is False
    assert result.actions_dispatched == 1
    assert result.frame_changed is False
    assert result.success is False


def test_smoke_cli_prints_stable_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert smoke.main() == 0
    first = capsys.readouterr().out
    assert smoke.main() == 0
    assert capsys.readouterr().out == first
    assert json.loads(first) == asdict(asyncio.run(smoke.run_smoke()))


def test_smoke_cli_reports_failed_grading(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def failed_smoke() -> smoke.SmokeResult:
        return smoke.SmokeResult(
            success=False, actions_dispatched=1, frame_changed=False
        )

    monkeypatch.setattr(smoke, "run_smoke", failed_smoke)
    assert smoke.main() == 1
    assert json.loads(capsys.readouterr().out)["success"] is False


def _png_pixel(image: bytes) -> bytes:
    """Validate the mock PNG chunks and decode its single RGB pixel."""
    assert image[:8] == b"\x89PNG\r\n\x1a\n"
    offset = 8
    compressed = b""
    kinds = []
    while offset < len(image):
        size = struct.unpack_from(">I", image, offset)[0]
        kind = image[offset + 4 : offset + 8]
        data = image[offset + 8 : offset + 8 + size]
        crc = struct.unpack_from(">I", image, offset + 8 + size)[0]
        assert crc == zlib.crc32(kind + data)
        kinds.append(kind)
        if kind == b"IHDR":
            assert struct.unpack(">IIBBBBB", data) == (1, 1, 8, 2, 0, 0, 0)
        if kind == b"IDAT":
            compressed += data
        offset += size + 12
    assert offset == len(image)
    assert kinds == [b"IHDR", b"IDAT", b"IEND"]
    scanline = zlib.decompress(compressed)
    assert len(scanline) == 4 and scanline[0] == 0
    return scanline[1:]


def test_mock_input_changes_valid_png_without_exposing_grader_state() -> None:
    target = MockTarget()
    backend = MockBackend(target)
    before = asyncio.run(backend.observe())
    assert _png_pixel(before.image_png) == b"\x00\x00\x00"
    assert set(before.model_dump()) == {
        "schema_version",
        "observation_id",
        "target_id",
        "connection_generation",
        "received_at",
        "capture",
        "geometry",
        "image_ref",
        "image_png",
    }

    acknowledgement = asyncio.run(
        backend.send(
            Action(
                operation=KeyPress(key="ENTER"),
                risk="low",
                run_id="test-run",
                action_id="test-action",
                target_id=before.target_id,
                observation_id=before.observation_id,
                connection_generation=before.connection_generation,
            )
        )
    )
    after = asyncio.run(backend.observe())
    assert target.confirmed is True
    assert _png_pixel(after.image_png) == b"\x00\xff\x00"
    assert target.received_keys == ["ENTER"]
    assert acknowledgement.status == "applied"


def test_mock_rejects_unsupported_input_without_changing_target() -> None:
    target = MockTarget()
    backend = MockBackend(target)
    observation = asyncio.run(backend.observe())
    acknowledgement = asyncio.run(
        backend.send(
            Action(
                operation=KeyPress(key="unsupported"),
                risk="low",
                run_id="test-run",
                action_id="test-action",
                target_id=observation.target_id,
                observation_id=observation.observation_id,
                connection_generation=observation.connection_generation,
            )
        )
    )
    assert acknowledgement.status == "rejected"
    assert acknowledgement.error is not None
    assert acknowledgement.error.code == "unsupported_operation"
    assert target.confirmed is False
    assert target.received_keys == []


def test_smoke_model_receives_only_public_task_and_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[AgentTask] = []

    async def inspect_inputs(
        self: MockModel, *, task: AgentTask, observation: Observation
    ) -> ActionProposal:
        seen.append(task)
        assert set(task.model_dump()) == {
            "schema_version",
            "task_id",
            "goal",
            "allowed_actions",
            "budgets",
        }
        assert "confirmed" not in observation.model_dump()
        assert "received_keys" not in observation.model_dump()
        return ActionProposal(operation=KeyPress(key="ENTER"), risk="low")

    monkeypatch.setattr(MockModel, "propose", inspect_inputs)
    assert asyncio.run(smoke.run_smoke()).success
    assert len(seen) == 1


@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
@pytest.mark.filterwarnings("ignore:A test tried to use socket.socket:UserWarning")
def test_default_suite_blocks_ip_sockets(family: socket.AddressFamily) -> None:
    with pytest.raises(SocketBlockedError):
        socket.socket(family, socket.SOCK_STREAM)
