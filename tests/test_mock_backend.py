"""Mock-only effect checks supplement the adapter-independent contract suite."""

import asyncio
import struct

import pytest
from pydantic import ValidationError

from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    Action,
    CoordinateTransform,
    Dimensions,
    KeyPress,
    MediaMount,
    Power,
)


def test_rejected_actions_do_not_reach_the_private_target() -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        old = await backend.observe()
        before = await backend.observe()
        common = {
            "run_id": "run",
            "action_id": "action",
            "target_id": before.target_id,
            "observation_id": before.observation_id,
            "connection_generation": before.connection_generation,
            "operation": KeyPress(key="ENTER"),
            "risk": "low",
        }
        for overrides, expected in (
            ({"observation_id": old.observation_id}, "stale_observation"),
            ({"target_id": "other"}, "wrong_target"),
            ({"connection_generation": 2}, "stale_connection"),
            ({"operation": KeyPress(key="unsupported")}, "unsupported_operation"),
            (
                {"operation": KeyPress(key="ENTER", modifiers=("ESC",))},
                "unsupported_operation",
            ),
            (
                {
                    "operation": MediaMount(media_ref="test-media"),
                    "risk": "consequential",
                },
                "unsupported_operation",
            ),
            (
                {"operation": Power(operation="reset"), "risk": "consequential"},
                "unsupported_operation",
            ),
        ):
            ack = await backend.send(Action.model_validate(common | overrides))
            assert ack.error is not None and ack.error.code == expected
            assert ack.status == "rejected" and ack.application == "not_applied"
            assert not target.confirmed and not target.received_keys
        valid = Action.model_validate(common)
        with pytest.raises(ValidationError):
            await backend.send(valid.model_copy(update={"connection_generation": True}))
        assert not target.received_keys
        ack = await backend.send(valid)
        assert ack.status == "applied" and target.confirmed
        assert target.received_keys == ["ENTER"]
        replay = await backend.send(valid)
        assert replay.error is not None and replay.error.code == "stale_observation"
        assert target.received_keys == ["ENTER"]

    asyncio.run(scenario())


def test_mock_resize_renders_declared_preview_dimensions() -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        geometry = CoordinateTransform(
            native=Dimensions(width=9, height=7), preview=Dimensions(width=3, height=2)
        )
        await backend.resize(geometry)
        before = await backend.observe()
        assert before.geometry == geometry
        assert struct.unpack_from(">II", before.image_png, 16) == (3, 2)
        again = await backend.observe()
        assert before.observation_id != again.observation_id
        assert before.image_png == again.image_png
        assert before.capture.liveness == again.capture.liveness == "unknown"

    asyncio.run(scenario())


@pytest.mark.parametrize("apply_before_failure", [False, True])
@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError, OSError, EOFError])
def test_target_transport_failure_consumes_reference_before_io(
    apply_before_failure: bool, failure: type[Exception]
) -> None:
    class FailingTarget(MockTarget):
        calls = 0

        def press(self, key: str) -> None:
            self.calls += 1
            if apply_before_failure:
                super().press(key)
            raise failure("injected target I/O failure")

    async def scenario() -> None:
        target = FailingTarget()
        backend = MockBackend(target)
        observation = await backend.observe()
        action = Action(
            run_id="run",
            action_id="fault-action",
            target_id=observation.target_id,
            observation_id=observation.observation_id,
            connection_generation=observation.connection_generation,
            operation=KeyPress(key="ENTER"),
            risk="low",
        )
        first = await backend.send(action)
        assert first.status == "uncertain" and first.application == "unknown"
        assert first.error is not None
        assert first.error.code == (
            "timeout" if failure is TimeoutError else "transport_error"
        )
        assert (
            first.run_id,
            first.action_id,
            first.target_id,
            first.connection_generation,
        ) == (
            action.run_id,
            action.action_id,
            action.target_id,
            action.connection_generation,
        )
        assert target.calls == 1
        assert target.confirmed is apply_before_failure
        assert target.received_keys == (["ENTER"] if apply_before_failure else [])
        retry = await backend.send(action)
        assert retry.status == "rejected" and retry.application == "not_applied"
        assert retry.error is not None and retry.error.code == "stale_observation"
        assert target.calls == 1
        assert target.received_keys == (["ENTER"] if apply_before_failure else [])

    asyncio.run(scenario())


def test_unexpected_target_exception_also_leaves_reference_consumed() -> None:
    class BrokenTarget(MockTarget):
        calls = 0

        def press(self, key: str) -> None:
            self.calls += 1
            super().press(key)
            raise RuntimeError("unexpected target bug")

    async def scenario() -> None:
        target = BrokenTarget()
        backend = MockBackend(target)
        observation = await backend.observe()
        action = Action(
            run_id="run",
            action_id="action",
            target_id=observation.target_id,
            observation_id=observation.observation_id,
            connection_generation=observation.connection_generation,
            operation=KeyPress(key="ENTER"),
            risk="low",
        )
        with pytest.raises(RuntimeError, match="unexpected target bug"):
            await backend.send(action)
        retry = await backend.send(action)
        assert retry.error is not None and retry.error.code == "stale_observation"
        assert target.calls == 1 and target.received_keys == ["ENTER"]

    asyncio.run(scenario())
