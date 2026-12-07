"""Reusable suite: depends on BackendFactory, never MockTarget or pixel answers."""

import asyncio
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    CoordinateTransform,
    Dimensions,
    MediaEject,
    MediaMount,
    Observation,
    Point,
    PointerClick,
    Power,
)
from tests.backend_harness import BackendFactory, BackendHarness


def action_for(harness: BackendHarness, observation: Observation) -> Action:
    return Action(
        run_id="contract-run",
        action_id="contract-action",
        target_id=observation.target_id,
        observation_id=observation.observation_id,
        connection_generation=observation.connection_generation,
        operation=harness.safe_operation,
        risk="low",
    )


async def assert_rejection(harness: BackendHarness, action: Action, code: str) -> None:
    ack = await harness.backend.send(action)
    assert ack.status == "rejected" and ack.application == "not_applied"
    assert ack.error is not None and ack.error.code == code
    assert (ack.run_id, ack.action_id, ack.target_id, ack.connection_generation) == (
        action.run_id,
        action.action_id,
        action.target_id,
        action.connection_generation,
    )
    assert Acknowledgement.model_validate_json(ack.model_dump_json()) == ack


def test_observe_and_dispatch_contract(backend_factory: BackendFactory) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            status = await harness.backend.status()
            before = await harness.observe()
            assert before.target_id == status.target_id
            assert before.connection_generation == status.connection_generation
            assert before.geometry == status.geometry
            assert before.received_at <= datetime.now(UTC)
            assert Observation.model_validate_json(before.model_dump_json()) == before
            action = action_for(harness, before)
            assert status.capabilities.supports(action)
            ack = await harness.backend.send(action)
            assert ack.status in {"applied", "accepted"}
            assert (
                ack.run_id,
                ack.action_id,
                ack.target_id,
                ack.connection_generation,
            ) == (
                action.run_id,
                action.action_id,
                action.target_id,
                action.connection_generation,
            )
            after = await harness.observe()
            assert after.observation_id != before.observation_id

    asyncio.run(scenario())


def test_new_observation_invalidates_old_reference(
    backend_factory: BackendFactory,
) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            old = await harness.observe()
            current = await harness.observe()
            assert old.observation_id != current.observation_id
            await assert_rejection(
                harness, action_for(harness, old), "stale_observation"
            )
            ack = await harness.backend.send(action_for(harness, current))
            assert ack.status in {"applied", "accepted"}

    asyncio.run(scenario())


def test_dispatch_consumes_reference(backend_factory: BackendFactory) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            action = action_for(harness, await harness.observe())
            assert (await harness.backend.send(action)).status in {
                "applied",
                "accepted",
            }
            await assert_rejection(harness, action, "stale_observation")

    asyncio.run(scenario())


def test_unknown_target_generation_and_reference(
    backend_factory: BackendFactory,
) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            action = action_for(harness, await harness.observe())
            for field, value, code in (
                ("target_id", "another-target", "wrong_target"),
                (
                    "connection_generation",
                    action.connection_generation + 1,
                    "stale_connection",
                ),
                ("observation_id", "unknown-observation", "stale_observation"),
            ):
                candidate = Action.model_validate({**action.model_dump(), field: value})
                await assert_rejection(harness, candidate, code)
            assert (await harness.backend.send(action)).status in {
                "applied",
                "accepted",
            }

    asyncio.run(scenario())


def test_optional_capabilities_return_typed_unsupported(
    backend_factory: BackendFactory,
) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            before = await harness.observe()
            status = await harness.backend.status()
            covered = 0
            for operation in (
                MediaMount(media_ref="fixture:disposable-media-v1"),
                MediaEject(),
                Power(operation="on"),
                Power(operation="off"),
                Power(operation="reset"),
            ):
                action = Action.model_validate(
                    {
                        **action_for(harness, before).model_dump(),
                        "operation": operation,
                        "risk": "consequential",
                    }
                )
                if status.capabilities.supports(action):
                    continue  # Never exercise supported media/power on an arbitrary target.
                covered += 1
                await assert_rejection(harness, action, "unsupported_operation")
            if not covered:
                pytest.skip(
                    "adapter has no unsupported optional operations; record this coverage gap"
                )
            assert (await harness.backend.send(action_for(harness, before))).status in {
                "applied",
                "accepted",
            }

    asyncio.run(scenario())


def test_coordinates_are_checked_before_transport_support(
    backend_factory: BackendFactory,
) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            before = await harness.observe()
            for space in ("native", "preview"):
                dimensions = (
                    before.geometry.native
                    if space == "native"
                    else before.geometry.preview
                )
                for x, y in ((dimensions.width, 0), (0, dimensions.height)):
                    point = Point.model_validate({"space": space, "x": x, "y": y})
                    action = Action.model_validate(
                        {
                            **action_for(harness, before).model_dump(),
                            "operation": PointerClick(point=point),
                        }
                    )
                    await assert_rejection(harness, action, "out_of_bounds")

    asyncio.run(scenario())


def test_reconnect_invalidates_old_generation(backend_factory: BackendFactory) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            if harness.reconnect is None:
                pytest.skip("adapter harness has no reconnect control")
            old = await harness.observe()
            await harness.reconnect()
            current = await harness.observe()
            assert current.connection_generation > old.connection_generation
            await assert_rejection(
                harness, action_for(harness, old), "stale_connection"
            )
            assert (
                await harness.backend.send(action_for(harness, current))
            ).status in {
                "applied",
                "accepted",
            }

    asyncio.run(scenario())


def test_resize_and_resize_back_invalidate_old_reference(
    backend_factory: BackendFactory,
) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            if harness.resize is None:
                pytest.skip("adapter harness has no resolution control")
            old = await harness.observe()
            changed = CoordinateTransform(
                native=Dimensions(width=3, height=2),
                preview=Dimensions(width=2, height=1),
            )
            await harness.resize(changed)
            await assert_rejection(
                harness, action_for(harness, old), "stale_observation"
            )
            current = await harness.observe()
            assert current.geometry == changed
            await harness.resize(old.geometry)
            await assert_rejection(
                harness, action_for(harness, old), "stale_observation"
            )
            await assert_rejection(
                harness,
                action_for(harness, current),
                "stale_observation",
            )
            refreshed = await harness.observe()
            assert (
                await harness.backend.send(action_for(harness, refreshed))
            ).status in {
                "applied",
                "accepted",
            }

    asyncio.run(scenario())


def test_disconnect_is_proven_pre_dispatch_rejection(
    backend_factory: BackendFactory,
) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            if harness.disconnect is None:
                pytest.skip("adapter harness has no disconnect control")
            action = action_for(harness, await harness.observe())
            await harness.disconnect()
            assert not (await harness.backend.status()).connected
            await assert_rejection(harness, action, "disconnected")

    asyncio.run(scenario())


def test_backend_revalidates_unsafe_model_copies(
    backend_factory: BackendFactory,
) -> None:
    async def scenario() -> None:
        async with backend_factory() as harness:
            action = action_for(harness, await harness.observe())
            with pytest.raises(ValidationError):
                await harness.backend.send(
                    action.model_copy(update={"schema_version": "2.0"})
                )
            assert (await harness.backend.send(action)).status in {
                "applied",
                "accepted",
            }

    asyncio.run(scenario())
