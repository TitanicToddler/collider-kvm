"""Real browser effects and private fixture checks beyond backend conformance."""

import asyncio
import socket
from io import BytesIO
from math import ceil, floor
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image, ImageChops
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from pytest_socket import SocketBlockedError

from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    CoordinateTransform,
    Dimensions,
    KeyPress,
    MediaMount,
    Observation,
    Operation,
    Point,
    PointerClick,
    PointerMove,
    Power,
)
from collider_kvm.simulator import SavedSimulatorState, SimulatorHarness, open_simulator
from collider_kvm.simulator.session import SimulatorInfrastructureError
from tests.backend_harness import assert_preview_image


def _action(observation: Observation, operation: Operation) -> Action:
    return Action(
        run_id="simulator-test",
        action_id="input",
        target_id=observation.target_id,
        observation_id=observation.observation_id,
        connection_generation=observation.connection_generation,
        operation=operation,
        risk="consequential" if isinstance(operation, (MediaMount, Power)) else "low",
    )


async def _send(sim: SimulatorHarness, operation: Operation) -> Acknowledgement:
    return await sim.backend.send(_action(await sim.backend.observe(), operation))


def test_real_keyboard_and_preview_clicks_have_independently_observed_effects() -> None:
    async def scenario() -> None:
        async with open_simulator(seed=2) as sim:
            initial = await sim.snapshot_state()
            # TAB focuses a real button; ENTER/SPACE must not activate it twice.
            await _send(sim, KeyPress(key="TAB"))
            ack = await _send(sim, KeyPress(key="ENTER"))
            assert ack.status == "accepted" and ack.application == "unknown"
            await _send(sim, KeyPress(key="SPACE"))
            keyed = await sim.snapshot_state()
            assert keyed.counter == initial.counter + 1
            assert keyed.enabled is not initial.enabled
            assert keyed.last_key == "SPACE"

            for selector, field in (("#increment", "counter"), ("#toggle", "enabled")):
                before = await sim.backend.observe()
                box = await sim._session.page.locator(selector).bounding_box()
                assert box is not None
                geometry = before.geometry
                point = Point(
                    space="preview",
                    x=int(
                        (box["x"] + box["width"] / 2)
                        * geometry.preview.width
                        / geometry.native.width
                    ),
                    y=int(
                        (box["y"] + box["height"] / 2)
                        * geometry.preview.height
                        / geometry.native.height
                    ),
                )
                native = geometry.to_native(point)
                assert box["x"] <= native.x + 0.5 < box["x"] + box["width"]
                assert box["y"] <= native.y + 0.5 < box["y"] + box["height"]
                previous = await sim.snapshot_state()
                ack = await sim.backend.send(_action(before, PointerClick(point=point)))
                assert ack.status == "accepted" and ack.application == "unknown"
                changed = await sim.snapshot_state()
                assert changed.counter == previous.counter + (field == "counter")
                assert changed.enabled == (
                    not previous.enabled if field == "enabled" else previous.enabled
                )
                assert changed.last_pointer is not None
                assert (changed.last_pointer.x, changed.last_pointer.y) == (
                    native.x,
                    native.y,
                )

            observation = await sim.backend.observe()
            assert set(observation.model_dump()) == {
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
            assert {name for name in dir(sim.backend) if not name.startswith("_")} == {
                "status",
                "observe",
                "send",
            }

    asyncio.run(scenario())


def test_keyboard_effects_change_visible_counter_and_setting_regions() -> None:
    async def scenario() -> None:
        async with open_simulator(seed=0) as sim:
            for key, selector in (("ENTER", "#counter"), ("SPACE", "#enabled")):
                before = await sim.backend.observe()
                box = await sim._session.page.locator(selector).bounding_box()
                assert box is not None
                scale_x = before.geometry.preview.width / before.geometry.native.width
                scale_y = before.geometry.preview.height / before.geometry.native.height
                bounds = (
                    floor(box["x"] * scale_x),
                    floor(box["y"] * scale_y),
                    ceil((box["x"] + box["width"]) * scale_x),
                    ceil((box["y"] + box["height"]) * scale_y),
                )
                # These noninteractive text regions exclude the challenge,
                # buttons, hover and focus outlines. No OS/font golden is used.
                assert bounds[0] > 0 and bounds[1] > 0
                prior = await sim.snapshot_state()
                ack = await sim.backend.send(_action(before, KeyPress(key=key)))
                assert ack.status == "accepted" and ack.application == "unknown"
                after = await sim.backend.observe()
                current = await sim.snapshot_state()
                if key == "ENTER":
                    assert current.counter == prior.counter + 1
                else:
                    assert current.enabled is not prior.enabled
                with (
                    Image.open(BytesIO(before.image_png)) as old_image,
                    Image.open(BytesIO(after.image_png)) as new_image,
                ):
                    difference = ImageChops.difference(
                        old_image.convert("RGB").crop(bounds),
                        new_image.convert("RGB").crop(bounds),
                    )
                    assert difference.getbbox() is not None, selector

    asyncio.run(scenario())


def test_seed_reset_reboot_and_saved_json_restart_preserve_defined_state(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        async with open_simulator(seed=19) as sim:
            initial = await sim.snapshot_state()
            await _send(sim, KeyPress(key="ENTER"))
            await _send(sim, KeyPress(key="SPACE"))
            await sim.reset(19)
            assert await sim.snapshot_state() == initial
            await _send(sim, KeyPress(key="ENTER"))
            await _send(sim, KeyPress(key="SPACE"))
            saved = await sim.save_state(tmp_path / "state.json")
            decoded = SavedSimulatorState.model_validate_json(
                (tmp_path / "state.json").read_text()
            )
            assert decoded == saved
            before = await sim.backend.observe()
            await sim.reboot()
            rebooted = await sim.snapshot_state()
            assert rebooted == saved.model_copy(update={"boots": saved.boots + 1})
            status = await sim.backend.status()
            assert status.connection_generation == before.connection_generation + 1
            stale = await sim.backend.send(_action(before, KeyPress(key="ENTER")))
            assert stale.error is not None and stale.error.code == "stale_connection"
            original_context = sim._session.context
            original_page = sim._session.page
        assert original_page.is_closed()
        async with open_simulator(saved_state=decoded) as restarted:
            assert restarted._session.context is not original_context
            assert await restarted.snapshot_state() == saved
            await _send(restarted, KeyPress(key="ENTER"))
            assert (await restarted.snapshot_state()).counter == saved.counter + 1

    asyncio.run(scenario())


def test_resize_decodes_tiny_and_anisotropic_previews_and_invalidates_actions() -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            before = await sim.backend.observe()
            for native, preview in (
                ((1, 1), (1, 1)),
                ((3, 2), (7, 1)),
                ((97, 65), (11, 37)),
            ):
                geometry = CoordinateTransform(
                    native=Dimensions(width=native[0], height=native[1]),
                    preview=Dimensions(width=preview[0], height=preview[1]),
                )
                await sim.resize(geometry)
                stale = await sim.backend.send(_action(before, KeyPress(key="ENTER")))
                assert (
                    stale.error is not None and stale.error.code == "stale_observation"
                )
                current = await sim.backend.observe()
                assert current.geometry == geometry
                assert_preview_image(current)
                point = Point(space="preview", x=preview[0] - 1, y=preview[1] - 1)
                expected = geometry.to_native(point)
                assert (
                    await sim.backend.send(_action(current, PointerMove(point=point)))
                ).status == "accepted"
                state = await sim.snapshot_state()
                assert state.last_pointer is not None
                assert (state.last_pointer.x, state.last_pointer.y) == (
                    expected.x,
                    expected.y,
                )
                before = await sim.backend.observe()

    asyncio.run(scenario())


def test_rejected_inputs_and_concurrent_old_reference_have_at_most_one_effect() -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            initial = await sim.snapshot_state()
            before = await sim.backend.observe()
            action = _action(before, KeyPress(key="ENTER"))
            for operation in (
                MediaMount(media_ref="private:unused"),
                Power(operation="reset"),
            ):
                rejected = await sim.backend.send(_action(before, operation))
                assert (
                    rejected.status == "rejected"
                    and rejected.application == "not_applied"
                )
                assert (
                    rejected.error is not None
                    and rejected.error.code == "unsupported_operation"
                )
            wrong = await sim.backend.send(
                action.model_copy(update={"target_id": "other"})
            )
            assert wrong.error is not None and wrong.error.code == "wrong_target"
            assert await sim.snapshot_state() == initial
            replies = await asyncio.gather(
                *(
                    sim.backend.send(
                        action.model_copy(update={"action_id": f"parallel-{index}"})
                    )
                    for index in range(3)
                )
            )
            assert sum(reply.status == "accepted" for reply in replies) == 1
            for reply in replies:
                if reply.status == "rejected":
                    assert (
                        reply.error is not None
                        and reply.error.code == "stale_observation"
                    )
            assert (await sim.snapshot_state()).counter == initial.counter + 1

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [PlaywrightTimeout, OSError, RuntimeError])
@pytest.mark.parametrize("after_effect", [False, True])
def test_dispatch_failure_consumes_reference_without_replaying_possible_effect(
    monkeypatch: pytest.MonkeyPatch,
    failure: type[Exception],
    after_effect: bool,
) -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            initial = await sim.snapshot_state()
            action = _action(await sim.backend.observe(), KeyPress(key="ENTER"))
            original = sim.backend._dispatch
            calls = 0

            async def fail(
                action: Action, native: Point | None, stopped: asyncio.Event
            ) -> None:
                nonlocal calls
                calls += 1
                if after_effect:
                    await original(action, native, stopped)
                raise failure("injected dispatch failure")

            monkeypatch.setattr(sim.backend, "_dispatch", fail)
            if failure is RuntimeError:
                with pytest.raises(RuntimeError, match="injected dispatch failure"):
                    await sim.backend.send(action)
            else:
                ack = await sim.backend.send(action)
                assert ack.status == "uncertain" and ack.application == "unknown"
                assert ack.error is not None
                assert ack.error.code == (
                    "timeout" if failure is PlaywrightTimeout else "transport_error"
                )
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
            retry = await sim.backend.send(action)
            assert retry.error is not None and retry.error.code == "stale_observation"
            assert calls == 1
            assert (await sim.snapshot_state()).counter == initial.counter + int(
                after_effect
            )

    asyncio.run(scenario())


def test_cancellation_after_completed_input_consumes_reference_and_finishes_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            initial = await sim.snapshot_state()
            action = _action(await sim.backend.observe(), KeyPress(key="ENTER"))
            original = sim.backend._dispatch
            effect_done = asyncio.Event()
            dispatch_finished = asyncio.Event()
            calls = 0

            async def blocked(
                action: Action, native: Point | None, stopped: asyncio.Event
            ) -> None:
                nonlocal calls
                calls += 1
                try:
                    await original(action, native, stopped)
                    effect_done.set()
                    await stopped.wait()
                finally:
                    dispatch_finished.set()

            monkeypatch.setattr(sim.backend, "_dispatch", blocked)
            dispatch = asyncio.create_task(sim.backend.send(action))
            try:
                await asyncio.wait_for(effect_done.wait(), timeout=2.0)
            finally:
                dispatch.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await dispatch
            assert dispatch.done() and dispatch_finished.is_set()
            await sim.reconnect()
            retry = await sim.backend.send(action)
            assert retry.error is not None and retry.error.code == "stale_connection"
            assert calls == 1
            assert (await sim.snapshot_state()).counter == initial.counter + 1

    asyncio.run(scenario())


def test_cancelling_native_down_waits_for_completion_and_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_simulator(seed=0) as sim:
            page = sim._session.page
            box = await page.locator("#increment").bounding_box()
            assert box is not None
            point = Point(
                space="native",
                x=int(box["x"] + box["width"] / 2),
                y=int(box["y"] + box["height"] / 2),
            )
            original_down = page.mouse.down
            entered, finish = asyncio.Event(), asyncio.Event()
            calls = 0

            async def delayed_down(
                *, button: Literal["left", "right", "middle"]
            ) -> None:
                nonlocal calls
                calls += 1
                await original_down(button=button)
                entered.set()
                await finish.wait()  # ACK delay after actual native mousedown.

            monkeypatch.setattr(page.mouse, "down", delayed_down)
            pending = asyncio.create_task(
                sim.backend.send(
                    _action(await sim.backend.observe(), PointerClick(point=point))
                )
            )
            await asyncio.wait_for(entered.wait(), 2)
            pending.cancel()
            await asyncio.sleep(0.02)
            assert not pending.done()  # Cleanup owns the issued down.
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert await sim.backend._input_idle()
            assert not (await sim.backend.status()).connected
            with pytest.raises(ConnectionError):
                await sim.backend.observe()
            await sim.reconnect()
            frame = await sim.backend.observe()
            counter = (await sim.snapshot_state()).counter
            await asyncio.sleep(0.05)
            assert frame.capture.liveness == "verified"
            assert (await sim.snapshot_state()).counter == counter == 1
            assert calls == 1

    asyncio.run(scenario())


def test_capture_rejects_cached_pixels_and_limits_liveness_to_simulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            sim._session.challenge = 0xFFFFFE  # Exercise nonzero challenge wrap.
            first = await sim.backend.observe()
            raw = await sim._session._capture_native()
            second = await sim.backend.observe()
            assert first.capture.source_frame_id != second.capture.source_frame_id
            assert second.capture.provenance == "adapter"
            assert second.capture.liveness == "verified"
            assert second.capture.liveness_evidence is not None
            assert "simulator-only" in second.capture.liveness_evidence
            assert "not physical" in second.capture.liveness_evidence
            assert second.capture.source_frame_id is not None
            assert second.capture.source_frame_id.startswith("simulator:")

            async def cached_capture() -> bytes:
                return raw

            with monkeypatch.context() as patch:
                patch.setattr(sim._session, "_capture_native", cached_capture)
                with pytest.raises(SimulatorInfrastructureError) as failure:
                    await sim.backend.observe()
                assert failure.value.stage == "capture"
                assert "render challenge" in str(failure.value.__cause__)
            stale = await sim.backend.send(_action(second, KeyPress(key="ENTER")))
            assert stale.error is not None and stale.error.code == "stale_observation"
            assert_preview_image(await sim.backend.observe())

    asyncio.run(scenario())


@pytest.mark.filterwarnings("ignore:A test tried to use socket.socket:UserWarning")
def test_browser_content_network_and_python_ip_sockets_stay_blocked() -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            result = await sim._session.page.evaluate("""async () => {
                const urls = ['https://external.invalid/leak', 'http://127.0.0.1:8765/leak'];
                return await Promise.all(urls.map(async url => {
                    try { await fetch(url); return 'opened'; }
                    catch { return 'blocked'; }
                }));
            }""")
            assert result == ["blocked", "blocked"]
            context = sim._session.context
            assert context is not None
            for url in ("https://external.invalid/leak", "http://127.0.0.1:8765/leak"):
                page = await context.new_page()
                try:
                    with pytest.raises(PlaywrightError):
                        await page.goto(url)
                    assert url in sim._session.blocked_requests
                finally:
                    await page.close()
            page = await context.new_page()
            try:
                for url in ("ws://external.invalid/leak", "ws://127.0.0.1:8765/leak"):
                    result = await page.evaluate(
                        """url => new Promise((resolve, reject) => {
                        const socket = new WebSocket(url);
                        const timer = setTimeout(() => reject(new Error('socket did not settle')), 2000);
                        const finish = value => { clearTimeout(timer); resolve(value); };
                        socket.onopen = () => { socket.close(); finish('opened'); };
                        socket.onerror = () => finish('blocked');
                        socket.onclose = () => finish('blocked');
                    })""",
                        url,
                    )
                    assert result == "blocked"
                    assert url in sim._session.blocked_requests
            finally:
                await page.close()
            for family in (socket.AF_INET, socket.AF_INET6):
                with pytest.raises(SocketBlockedError):
                    socket.socket(family, socket.SOCK_STREAM)

    asyncio.run(scenario())
