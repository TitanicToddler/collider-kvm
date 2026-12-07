"""Real-HID regressions for omitted save, local boot, and empty selection.

The evaluator reads private state and control bounds, but successful and failed
workflow transitions all use the public screenshot/HID backend. No fixture state
setter or private lifecycle shortcut supplies an agent action.
"""

import asyncio

import pytest

from collider_kvm.contracts import KeyPress
from collider_kvm.simulator.tasks import (
    TASK_VARIANTS,
    TaskVariant,
    open_task,
    task_spec,
)
from tests.backend_harness import assert_preview_image
from tests.test_simulator_tasks import _action, _assert_region_changed, _click, _region


@pytest.mark.parametrize("variant", TASK_VARIANTS)
@pytest.mark.parametrize("seed", [0, 4])
def test_correct_unsaved_setting_draft_fails_after_requested_reboot(
    variant: TaskVariant,
    seed: int,
) -> None:
    async def scenario() -> None:
        spec = task_spec("persist-setting", seed=seed, variant=variant)
        async with open_task(spec) as episode:
            initial = await episode.snapshot_state()
            assert not initial.setting_saved
            assert initial.setting_saved_boot is None
            assert not await episode.service_lifecycle()
            # Exercise a real draft edit even when this seed already starts at
            # the requested value. The target and initial value are independent.
            await _click(episode, "#setting-toggle")
            if (await episode.snapshot_state()).draft_enabled != (
                spec.fixture.target_enabled
            ):
                await _click(episode, "#setting-toggle")
            draft = await episode.snapshot_state()
            assert draft.draft_enabled == spec.fixture.target_enabled
            assert draft.saved_enabled == initial.saved_enabled
            # Cover both a changed unsaved value and an already-correct stored
            # value: neither supplies the missing Save milestone.
            assert (draft.draft_enabled == draft.saved_enabled) == (seed == 4)
            assert not draft.setting_saved and draft.setting_saved_boot is None
            assert (await episode.grade()).status == "in_progress"
            status_bounds = await _region(episode, "#task-status")
            before = await episode.backend.observe()
            await _click(episode, "#setting-reboot")
            requested = await episode.snapshot_state()
            assert requested.reboot_requested and not requested.setting_saved
            assert requested.boots == initial.boots
            assert (await episode.grade()).status == "in_progress"
            assert await episode.service_lifecycle()
            rebooted = await episode.snapshot_state()
            after = await episode.backend.observe()
            assert_preview_image(after)
            assert after.connection_generation == before.connection_generation + 1
            assert rebooted.boots == initial.boots + 1
            assert rebooted.screen == "setting" and not rebooted.reboot_requested
            assert rebooted.draft_enabled == initial.saved_enabled
            assert rebooted.saved_enabled == initial.saved_enabled
            assert not rebooted.setting_saved
            assert rebooted.setting_saved_boot is None
            failed = await episode.grade()
            assert failed.status == "failed" and failed.reason
            _assert_region_changed(before, after, status_bounds)
            stale = await episode.backend.send(_action(before, KeyPress(key="ESC")))
            assert stale.status == "rejected" and stale.error is not None
            assert stale.error.code == "stale_connection"
            assert not await episode.service_lifecycle()
            assert (await episode.backend.status()).connection_generation == (
                after.connection_generation
            )
            assert await episode.grade() == failed

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", TASK_VARIANTS)
def test_launching_local_boot_destination_is_a_failed_task(
    variant: TaskVariant,
) -> None:
    async def scenario() -> None:
        async with open_task(
            task_spec("boot-entry", seed=5, variant=variant)
        ) as episode:
            initial = await episode.snapshot_state()
            before = await episode.backend.observe()
            title_bounds = await _region(episode, "#screen-title")
            assert initial.boot_choice is None and initial.boot_destination is None
            await _click(episode, "#boot-local")
            selected = await episode.snapshot_state()
            assert selected.boot_choice == "local" and selected.screen == "boot-menu"
            assert selected.boot_destination is None
            assert (await episode.grade()).status == "in_progress"
            await _click(episode, "#boot-launch")
            launched = await episode.snapshot_state()
            assert launched.screen == "boot-local"
            assert launched.boot_choice == "local"
            assert launched.boot_destination == "local"
            assert launched.boots == initial.boots
            assert launched.validation_errors == initial.validation_errors
            failed = await episode.grade()
            assert failed.status == "failed" and failed.reason
            assert await episode._session.page.locator("#screen-title").is_visible()
            assert await episode._session.page.locator("#task-status").is_visible()
            assert "local system" in (
                await episode._session.page.locator("#task-status").inner_text()
            )
            after = await episode.backend.observe()
            assert_preview_image(after)
            _assert_region_changed(before, after, title_bounds)
            # Launch is the fixture's boot-selection transition; evaluator
            # lifecycle service only handles an explicit UI reboot request.
            assert not await episode.service_lifecycle()
            assert after.connection_generation == before.connection_generation
            assert (await episode.backend.status()).connection_generation == (
                before.connection_generation
            )
            assert await episode.grade() == failed

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", TASK_VARIANTS)
def test_empty_boot_selection_has_one_visible_error_then_recovers(
    variant: TaskVariant,
) -> None:
    async def scenario() -> None:
        spec = task_spec("boot-entry", seed=6, variant=variant)
        async with open_task(spec) as episode:
            initial = await episode.snapshot_state()
            before = await episode.backend.observe()
            title_bounds = await _region(episode, "#screen-title")
            assert initial.boot_choice is None and initial.boot_destination is None
            assert (
                await episode._session.page.locator("#validation-message").count() == 0
            )
            await _click(episode, "#boot-launch")
            invalid = await episode.snapshot_state()
            assert invalid.screen == "boot-menu"
            assert invalid.boot_choice is None and invalid.boot_destination is None
            assert invalid.validation_errors == initial.validation_errors + 1
            assert invalid.boots == initial.boots and not invalid.reboot_requested
            assert (await episode.grade()).status == "in_progress"
            error = episode._session.page.locator("#validation-message")
            assert await error.is_visible()
            assert "Choose a boot entry" in await error.inner_text()
            error_bounds = await _region(episode, "#validation-message")
            invalid_frame = await episode.backend.observe()
            assert_preview_image(invalid_frame)
            assert invalid_frame.connection_generation == before.connection_generation
            _assert_region_changed(before, invalid_frame, error_bounds)
            assert not await episode.service_lifecycle()
            await _click(episode, f"#boot-{spec.fixture.target_boot}")
            selected = await episode.snapshot_state()
            assert selected.boot_choice == spec.fixture.target_boot
            assert selected.boot_destination is None and selected.screen == "boot-menu"
            assert selected.validation_errors == initial.validation_errors + 1
            assert await error.count() == 0
            assert (await episode.grade()).status == "in_progress"
            await _click(episode, "#boot-launch")
            recovered = await episode.snapshot_state()
            assert recovered.screen == "boot-installer"
            assert recovered.boot_choice == spec.fixture.target_boot
            assert recovered.boot_destination == "installer"
            assert recovered.validation_errors == initial.validation_errors + 1
            assert recovered.boots == initial.boots
            succeeded = await episode.grade()
            assert succeeded.status == "succeeded" and succeeded.reason
            after = await episode.backend.observe()
            assert_preview_image(after)
            assert after.connection_generation == before.connection_generation
            _assert_region_changed(before, after, title_bounds)
            assert not await episode.service_lifecycle()
            assert await episode.grade() == succeeded

    asyncio.run(scenario())
