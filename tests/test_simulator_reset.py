"""Seed reset restores rendered and navigable state, not only fixture records."""

import asyncio
from io import BytesIO

import pytest
from PIL import Image
from playwright.async_api import Page

from collider_kvm.contracts import (
    Action,
    CoordinateTransform,
    Dimensions,
    KeyPress,
    Observation,
    Operation,
    Point,
    PointerMove,
)
from collider_kvm.simulator import SimulatorHarness, open_simulator


def _action(observation: Observation, operation: Operation) -> Action:
    return Action(
        run_id="reset-regression",
        action_id="input",
        target_id=observation.target_id,
        observation_id=observation.observation_id,
        connection_generation=observation.connection_generation,
        operation=operation,
        risk="low",
    )


async def _send(sim: SimulatorHarness, operation: Operation) -> None:
    ack = await sim.backend.send(_action(await sim.backend.observe(), operation))
    assert ack.status == "accepted" and ack.application == "unknown"


async def _transient_ui(sim: SimulatorHarness) -> object:
    return await sim._session.page.evaluate("""() => ({
        active: document.activeElement.tagName + '#' + document.activeElement.id,
        hovered: [...document.querySelectorAll('button:hover')].map(node => node.id)
    })""")


def _visible_pixels(observation: Observation) -> bytes:
    # Native=preview avoids any resampling halo. Only the verified challenge pixel
    # is nondeterministic; compare every other rendered pixel, including controls.
    assert observation.geometry.native == observation.geometry.preview
    with Image.open(BytesIO(observation.image_png)) as source:
        source.load()
        image = source.convert("RGB")
        image.putpixel((0, 0), (0, 0, 0))
        return image.tobytes()


def test_reset_recreates_fresh_render_and_subsequent_tab_navigation() -> None:
    async def scenario() -> None:
        geometry = CoordinateTransform(
            native=Dimensions(width=640, height=480),
            preview=Dimensions(width=640, height=480),
        )
        async with open_simulator(seed=19, geometry=geometry) as sim:
            baseline_state = await sim.snapshot_state()
            baseline_ui = await _transient_ui(sim)
            baseline_pixels = _visible_pixels(await sim.backend.observe())
            assert baseline_ui == {"active": "BODY#", "hovered": []}
            assert baseline_state.boots == 0 and baseline_state.last_pointer is None

            await _send(sim, KeyPress(key="TAB"))
            first_tab_ui = await _transient_ui(sim)
            first_tab_pixels = _visible_pixels(await sim.backend.observe())
            assert first_tab_ui == {"active": "BUTTON#toggle", "hovered": []}
            assert first_tab_pixels != baseline_pixels
            await _send(sim, KeyPress(key="TAB"))
            box = await sim._session.page.locator("#increment").bounding_box()
            assert box is not None
            await _send(
                sim,
                PointerMove(
                    point=Point(
                        space="native",
                        x=int(box["x"] + box["width"] / 2),
                        y=int(box["y"] + box["height"] / 2),
                    )
                ),
            )
            await _send(sim, KeyPress(key="ENTER"))
            changed_ui = await _transient_ui(sim)
            assert changed_ui == {
                "active": "BUTTON#increment",
                "hovered": ["increment"],
            }
            assert (await sim.snapshot_state()).last_pointer is not None
            old_page = sim._session.page
            before_reset = await sim.backend.observe()
            await sim.reset(19)

            assert old_page.is_closed()
            assert sim._session.page is not old_page
            assert await sim.snapshot_state() == baseline_state
            assert await _transient_ui(sim) == baseline_ui
            after_reset = await sim.backend.observe()
            assert (
                after_reset.connection_generation
                == before_reset.connection_generation + 1
            )
            assert _visible_pixels(after_reset) == baseline_pixels
            stale = await sim.backend.send(_action(before_reset, KeyPress(key="ENTER")))
            assert stale.status == "rejected" and stale.application == "not_applied"
            assert stale.error is not None and stale.error.code == "stale_connection"
            assert await sim.snapshot_state() == baseline_state

            # Blurring a retained page would leave its TAB cursor at increment.
            await _send(sim, KeyPress(key="TAB"))
            assert await _transient_ui(sim) == first_tab_ui
            assert _visible_pixels(await sim.backend.observe()) == first_tab_pixels
            assert (await sim.snapshot_state()).last_pointer is None

    asyncio.run(scenario())


@pytest.mark.parametrize("size", [(1, 1), (3, 2)])
def test_reset_after_tiny_resize_has_fresh_navigation_and_no_pointer_history(
    size: tuple[int, int],
) -> None:
    async def scenario() -> None:
        geometry = CoordinateTransform(
            native=Dimensions(width=size[0], height=size[1]),
            preview=Dimensions(width=size[0], height=size[1]),
        )
        async with open_simulator(seed=5, geometry=geometry) as fresh:
            baseline = await fresh.snapshot_state()
            baseline_pixels = _visible_pixels(await fresh.backend.observe())
            baseline_ui = await _transient_ui(fresh)
            await _send(fresh, KeyPress(key="TAB"))
            first_tab_ui = await _transient_ui(fresh)

        async with open_simulator(seed=5) as reused:
            await _send(reused, KeyPress(key="TAB"))
            await _send(reused, PointerMove(point=Point(space="native", x=100, y=100)))
            await reused.resize(geometry)
            await reused.reset(5)
            assert await reused.snapshot_state() == baseline
            assert await _transient_ui(reused) == baseline_ui
            assert _visible_pixels(await reused.backend.observe()) == baseline_pixels
            await _send(reused, KeyPress(key="TAB"))
            assert await _transient_ui(reused) == first_tab_ui
            assert (await reused.snapshot_state()).last_pointer is None

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_stage", ["create", "initialize"])
def test_failed_page_replacement_disconnects_and_invalidates_reference(
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            before = await sim.backend.observe()
            old_page = sim._session.page
            context = sim._session.context
            assert context is not None
            original_new_page = context.new_page
            created: list[Page] = []

            async def replacement_page() -> Page:
                if failure_stage == "create":
                    raise RuntimeError("injected page replacement failure")
                page = await original_new_page()
                created.append(page)

                async def failed_move(x: float, y: float) -> None:
                    raise RuntimeError("injected page replacement failure")

                monkeypatch.setattr(page.mouse, "move", failed_move)
                return page

            monkeypatch.setattr(context, "new_page", replacement_page)
            with pytest.raises(RuntimeError, match="injected page replacement failure"):
                await sim.reset(5)
            assert old_page.is_closed()
            assert all(page.is_closed() for page in created)
            assert not (await sim.backend.status()).connected
            with pytest.raises(ConnectionError, match="disconnected"):
                await sim.backend.observe()
            rejected = await sim.backend.send(_action(before, KeyPress(key="ENTER")))
            assert (
                rejected.status == "rejected" and rejected.application == "not_applied"
            )
            assert rejected.error is not None and rejected.error.code == "disconnected"
            assert rejected.connection_generation == before.connection_generation

    asyncio.run(scenario())


def test_reset_preserves_an_explicit_logical_disconnect() -> None:
    async def scenario() -> None:
        async with open_simulator() as sim:
            await sim.disconnect()
            await sim.reset(5)
            assert not (await sim.backend.status()).connected
            assert (await sim.snapshot_state()).seed == 5
            with pytest.raises(ConnectionError, match="disconnected"):
                await sim.backend.observe()

    asyncio.run(scenario())
