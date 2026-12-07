"""Focused reboot-integrity faults after actual public screenshot/HID input.

Private fault injection is evaluator test setup, never an agent operation. These
tests establish fail-closed lifecycle reporting, not native-input rollback or a
general fault scheduler.
"""

import asyncio
from typing import Any

import pytest
from playwright.async_api import Response
from pydantic import ValidationError

from collider_kvm.contracts import Action, KeyPress, Observation, Point, PointerClick
from collider_kvm.simulator.tasks import (
    TaskEpisode,
    TaskKind,
    TaskSnapshot,
    open_task,
    task_spec,
)
from tests.backend_harness import assert_preview_image


def _action(frame: Observation) -> Action:
    return Action(
        run_id="task-lifecycle-regression",
        action_id="input",
        target_id=frame.target_id,
        observation_id=frame.observation_id,
        connection_generation=frame.connection_generation,
        operation=KeyPress(key="ESC"),
        risk="low",
    )


def _assert_current_reference(episode: TaskEpisode, frame: Observation) -> None:
    assert episode._session.observation == frame


async def _click(episode: TaskEpisode, selector: str) -> None:
    frame = await episode.backend.observe()
    assert_preview_image(frame)
    box = await episode._session.page.locator(selector).bounding_box()
    assert box is not None, selector
    point = Point(
        space="preview",
        x=int(
            (box["x"] + box["width"] / 2)
            * frame.geometry.preview.width
            / frame.geometry.native.width
        ),
        y=int(
            (box["y"] + box["height"] / 2)
            * frame.geometry.preview.height
            / frame.geometry.native.height
        ),
    )
    action = _action(frame).model_copy(update={"operation": PointerClick(point=point)})
    reply = await episode.backend.send(action)
    assert reply.status == "accepted" and reply.application == "unknown"


async def _request_reboot(episode: TaskEpisode) -> Observation:
    if episode.spec.kind == "persist-setting":
        if (
            await episode.snapshot_state()
        ).draft_enabled != episode.spec.fixture.target_enabled:
            await _click(episode, "#setting-toggle")
        await _click(episode, "#setting-save")
        await _click(episode, "#setting-reboot")
        assert (await episode.snapshot_state()).setting_saved
    else:
        assert episode.spec.kind == "synthetic-install"
        for selector in (
            f"#install-{episode.spec.fixture.target_disk}",
            "#install-next",
            "#install-confirm",
            "#install-write",
            "#install-reboot",
        ):
            await _click(episode, selector)
        assert (await episode.snapshot_state()).installation_written
    state = await episode.snapshot_state()
    assert state.reboot_requested
    frame = await episode.backend.observe()
    assert_preview_image(frame)
    return frame


async def _override_snapshot(episode: TaskEpisode, patch: dict[str, object]) -> None:
    await episode._session.page.evaluate(
        """patch => {
            const original = window.fixture;
            window.fixture = Object.freeze({
                ...original,
                state: () => ({...original.state(), ...patch})
            });
        }""",
        patch,
    )


async def _assert_disconnected(
    episode: TaskEpisode, frame: Observation, *, generation: int
) -> None:
    assert episode._session.observation is None
    status = await episode.backend.status()
    assert not status.connected
    assert status.connection_generation == generation
    with pytest.raises(ConnectionError, match="disconnected"):
        await episode.backend.observe()
    reply = await episode.backend.send(_action(frame))
    assert reply.status == "rejected" and reply.application == "not_applied"
    assert reply.error is not None and reply.error.code == "disconnected"
    with pytest.raises(ConnectionError, match="disconnected"):
        await episode.service_lifecycle()

    # Private diagnostics may inspect native effects after failure. Neither
    # grading nor reset may sample or mutate that unusable episode, however.
    page = episode._session.page
    target = await page.evaluate(
        "() => ({state: window.fixture.state(), storage: {...localStorage}})"
    )
    metadata = (
        episode.spec,
        episode._terminal,
        episode._deadline,
        episode._last_clock,
        episode._session.generation,
        episode._session.observation,
    )

    def forbidden_clock() -> float:
        raise AssertionError("disconnected grading sampled the clock")

    async def forbidden_snapshot() -> TaskSnapshot:
        raise AssertionError("disconnected grading inspected live target state")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(episode, "_clock", forbidden_clock)
        patch.setattr(episode, "_snapshot", forbidden_snapshot)
        with pytest.raises(ConnectionError, match="disconnected"):
            await episode.grade()
        for replacement in (
            None,
            task_spec("setup-wizard", seed=7, variant="heldout-console"),
        ):
            with pytest.raises(ConnectionError, match="disconnected"):
                await episode.reset(replacement)
    assert (
        episode.spec,
        episode._terminal,
        episode._deadline,
        episode._last_clock,
        episode._session.generation,
        episode._session.observation,
    ) == metadata
    assert episode._session.page is page
    assert not (await episode.backend.status()).connected
    assert (
        await page.evaluate(
            "() => ({state: window.fixture.state(), storage: {...localStorage}})"
        )
        == target
    )


def test_ui_reboot_verifies_identity_increment_consumption_and_noop_reference() -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            initial = await episode.backend.observe()
            state = await episode.snapshot_state()
            assert not await episode.service_lifecycle()
            _assert_current_reference(episode, initial)
            assert await episode.snapshot_state() == state
            assert (await episode.backend.status()).connection_generation == (
                initial.connection_generation
            )

            before = await _request_reboot(episode)
            state = await episode.snapshot_state()
            await episode._session.page.evaluate(
                "() => { window.beforeReboot = true; }"
            )
            assert await episode.service_lifecycle()
            after = await episode.snapshot_state()
            assert (after.kind, after.seed, after.variant) == (
                state.kind,
                state.seed,
                state.variant,
            )
            assert after.boots == state.boots + 1
            assert not after.reboot_requested
            assert not await episode._session.page.evaluate(
                "() => Object.hasOwn(window, 'beforeReboot')"
            )
            assert episode._session.observation is None
            status = await episode.backend.status()
            assert status.connected
            assert status.connection_generation == before.connection_generation + 1
            stale = await episode.backend.send(_action(before))
            assert stale.status == "rejected"
            assert stale.error is not None and stale.error.code == "stale_connection"
            assert (await episode.grade()).status == "succeeded"

            fresh = await episode.backend.observe()
            assert_preview_image(fresh)
            assert not await episode.service_lifecycle()
            _assert_current_reference(episode, fresh)
            assert (await episode.backend.status()).connection_generation == (
                fresh.connection_generation
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "patch",
    [{"kind": "setup-wizard"}, {"seed": 1}, {"variant": "heldout-console"}],
)
@pytest.mark.parametrize("request_reboot", [False, True])
def test_reboot_rejects_preexisting_episode_identity_mismatch(
    patch: dict[str, object], request_reboot: bool
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            frame = (
                await _request_reboot(episode)
                if request_reboot
                else await episode.backend.observe()
            )
            assert_preview_image(frame)
            await _override_snapshot(episode, patch)
            with pytest.raises(RuntimeError, match="different episode identity"):
                await episode.service_lifecycle()
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"kind": "setup-wizard"}, "preserve episode identity"),
        ({"seed": 1}, "preserve episode identity"),
        ({"variant": "heldout-console"}, "preserve episode identity"),
        ({"boots": 0}, "boot count exactly once"),
        ({"boots": 2}, "boot count exactly once"),
        ({"reboot_requested": True}, "consume the UI request"),
    ],
)
def test_reboot_rejects_invalid_post_reload_lifecycle(
    monkeypatch: pytest.MonkeyPatch, patch: dict[str, object], message: str
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            frame = await _request_reboot(episode)
            reload = episode._session.page.reload

            async def reload_with_fault(**kwargs: Any) -> Response | None:
                response = await reload(**kwargs)
                await _override_snapshot(episode, patch)
                return response

            monkeypatch.setattr(episode._session.page, "reload", reload_with_fault)
            with pytest.raises(RuntimeError, match=message):
                await episode.service_lifecycle()
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation + 1
            )

    asyncio.run(scenario())


def test_reboot_rejects_invalid_post_reload_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            frame = await _request_reboot(episode)
            reload = episode._session.page.reload

            async def reload_with_fault(**kwargs: Any) -> Response | None:
                response = await reload(**kwargs)
                await _override_snapshot(episode, {"boots": 2**53})
                return response

            monkeypatch.setattr(episode._session.page, "reload", reload_with_fault)
            with pytest.raises(ValidationError):
                await episode.service_lifecycle()
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation + 1
            )

    asyncio.run(scenario())


def test_corrupt_storage_default_identity_cannot_masquerade_as_reboot() -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            frame = await _request_reboot(episode)
            await episode._session.page.evaluate(
                """() => {
                    const keys = Object.keys(localStorage).filter(
                        key => key.startsWith('collider-task-fixture-')
                    );
                    if (keys.length !== 1) throw new Error('unexpected task storage');
                    localStorage.setItem(keys[0], 'corrupt');
                }"""
            )
            with pytest.raises(RuntimeError, match="boot count exactly once"):
                await episode.service_lifecycle()
            after = await episode.snapshot_state()
            assert (after.kind, after.seed, after.variant) == (
                episode.spec.kind,
                episode.spec.seed,
                episode.spec.variant,
            )
            assert after.boots == 0 and not after.setting_saved
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation + 1
            )

    asyncio.run(scenario())


def test_reload_exception_disconnects_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            frame = await _request_reboot(episode)

            async def failing_reload(**kwargs: Any) -> Response | None:
                raise OSError("injected reload transport failure")

            monkeypatch.setattr(episode._session.page, "reload", failing_reload)
            with pytest.raises(OSError, match="injected reload transport failure"):
                await episode.service_lifecycle()
            assert (await episode.snapshot_state()).boots == 0
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation + 1
            )

        # The failed context cannot recover. A separate context owns a fresh,
        # usable target and still supports ordinary grading, HID and reset.
        spec = task_spec("persist-setting", seed=4)
        async with open_task(spec) as fresh:
            assert (await fresh.backend.status()).connected
            assert (await fresh.grade()).status == "in_progress"
            await _click(fresh, "#setting-save")
            assert (await fresh.snapshot_state()).setting_saved
            before = await fresh.backend.observe()
            await fresh.reset()
            assert (await fresh.backend.status()).connected
            assert fresh._session.generation == before.connection_generation + 1
            assert not (await fresh.snapshot_state()).setting_saved
            assert (await fresh.grade()).status == "in_progress"

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["persist-setting", "synthetic-install"])
def test_error_after_actual_reload_keeps_completed_target_ungradable(
    monkeypatch: pytest.MonkeyPatch, kind: TaskKind
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec(kind, seed=0)) as episode:
            frame = await _request_reboot(episode)
            reload = episode._session.page.reload

            async def reload_then_error(**kwargs: Any) -> Response | None:
                await reload(**kwargs)
                raise OSError("injected error after actual reload")

            monkeypatch.setattr(episode._session.page, "reload", reload_then_error)
            with pytest.raises(OSError, match="after actual reload"):
                await episode.service_lifecycle()
            state = await episode.snapshot_state()
            assert state.boots == 1 and not state.reboot_requested
            if kind == "persist-setting":
                assert state.setting_saved
                assert state.saved_enabled == episode.spec.fixture.target_enabled
            else:
                assert state.installation_booted and state.installation_written
                assert state.disk_choice == episode.spec.fixture.target_disk
            assert episode._terminal is None
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation + 1
            )
            assert episode._terminal is None

    asyncio.run(scenario())


def test_lifecycle_disconnection_takes_precedence_over_latched_success() -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            await _request_reboot(episode)
            assert await episode.service_lifecycle()
            terminal = await episode.grade()
            assert terminal.status == "succeeded"
            assert await episode.grade() == terminal
            frame = await episode.backend.observe()
            await _override_snapshot(episode, {"kind": "setup-wizard"})
            with pytest.raises(RuntimeError, match="different episode identity"):
                await episode.service_lifecycle()
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation
            )
            assert episode._terminal == terminal

    asyncio.run(scenario())


def test_local_cancellation_after_reload_disconnects_without_claiming_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting", seed=0)) as episode:
            frame = await _request_reboot(episode)
            reload = episode._session.page.reload
            reloaded = asyncio.Event()
            never = asyncio.Event()

            async def reload_then_wait(**kwargs: Any) -> Response | None:
                response = await reload(**kwargs)
                reloaded.set()
                await never.wait()
                return response

            monkeypatch.setattr(episode._session.page, "reload", reload_then_wait)
            service = asyncio.create_task(episode.service_lifecycle())
            try:
                await asyncio.wait_for(reloaded.wait(), timeout=5.0)
                service.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await service
            finally:
                if not service.done():
                    service.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await service
            # The real reload already happened, but the local service could not
            # establish its postconditions. Disconnect rather than report True.
            assert episode._session.native.pending
            assert not await episode.backend._input_idle()
            with pytest.raises(ConnectionError, match="owned"):
                await episode.snapshot_state()
            # Independent evaluator evidence is allowed while public reuse stays
            # blocked; it must not be mistaken for native-command settlement.
            private = TaskSnapshot.model_validate(
                await episode._session.page.evaluate("() => window.fixture.state()")
            )
            assert private.boots == 1
            never.set()
            assert await episode._session.native.drain(
                asyncio.get_running_loop().time() + 2
            )
            assert (await episode.snapshot_state()).boots == 1
            await _assert_disconnected(
                episode, frame, generation=frame.connection_generation + 1
            )

    asyncio.run(scenario())
