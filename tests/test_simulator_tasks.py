"""Independent task outcomes driven by real public screenshots and HID.

Private DOM reads only locate controls or inspect render text; they never perform
successful task actions or supply fixture setters to the planner. These scripted
paths are repeatability checks, not real-model or held-out generalization claims.
"""

import asyncio
from io import BytesIO
from math import ceil, floor

import pytest
from PIL import Image, ImageChops
from pydantic import ValidationError

from collider_kvm.contracts import (
    Action,
    ActionProposal,
    AgentTask,
    KeyPress,
    Observation,
    Operation,
    Point,
    PointerClick,
)
from collider_kvm.simulator.tasks import (
    TaskEpisode,
    TaskKind,
    TaskSpec,
    TaskVariant,
    open_task,
    task_spec,
)
from tests.backend_harness import assert_preview_image
from tests.runtime_helpers import fixture_step as execute_step

KINDS: tuple[TaskKind, ...] = (
    "persist-setting",
    "setup-wizard",
    "boot-entry",
    "synthetic-install",
)
VARIANTS: tuple[TaskVariant, ...] = ("dev-classic", "heldout-console")


def _action(observation: Observation, operation: Operation) -> Action:
    return Action(
        run_id="task-regression",
        action_id="input",
        target_id=observation.target_id,
        observation_id=observation.observation_id,
        connection_generation=observation.connection_generation,
        operation=operation,
        risk="low",
    )


async def _key(episode: TaskEpisode, key: str) -> None:
    observation = await episode.backend.observe()
    assert_preview_image(observation)
    acknowledgement = await episode.backend.send(
        _action(observation, KeyPress(key=key))
    )
    assert acknowledgement.status == "accepted"
    assert acknowledgement.application == "unknown"


async def _click(episode: TaskEpisode, selector: str) -> None:
    observation = await episode.backend.observe()
    assert_preview_image(observation)
    box = await episode._session.page.locator(selector).bounding_box()
    assert box is not None, selector
    point = Point(
        space="preview",
        x=int(
            (box["x"] + box["width"] / 2)
            * observation.geometry.preview.width
            / observation.geometry.native.width
        ),
        y=int(
            (box["y"] + box["height"] / 2)
            * observation.geometry.preview.height
            / observation.geometry.native.height
        ),
    )
    native = observation.geometry.to_native(point)
    assert box["x"] <= native.x + 0.5 < box["x"] + box["width"], selector
    assert box["y"] <= native.y + 0.5 < box["y"] + box["height"], selector
    acknowledgement = await episode.backend.send(
        _action(observation, PointerClick(point=point))
    )
    assert acknowledgement.status == "accepted"
    assert acknowledgement.application == "unknown"


async def _region(episode: TaskEpisode, selector: str) -> tuple[int, int, int, int]:
    observation = await episode.backend.observe()
    box = await episode._session.page.locator(selector).bounding_box()
    assert box is not None, selector
    scale_x = observation.geometry.preview.width / observation.geometry.native.width
    scale_y = observation.geometry.preview.height / observation.geometry.native.height
    bounds = (
        floor(box["x"] * scale_x),
        floor(box["y"] * scale_y),
        ceil((box["x"] + box["width"]) * scale_x),
        ceil((box["y"] + box["height"]) * scale_y),
    )
    assert bounds[0] > 2 and bounds[1] > 2
    return bounds


def _assert_region_changed(
    before: Observation, after: Observation, bounds: tuple[int, int, int, int]
) -> None:
    with (
        Image.open(BytesIO(before.image_png)) as old_image,
        Image.open(BytesIO(after.image_png)) as new_image,
    ):
        assert (
            ImageChops.difference(
                old_image.convert("RGB").crop(bounds),
                new_image.convert("RGB").crop(bounds),
            ).getbbox()
            is not None
        )


def _assert_same_scene(before: Observation, after: Observation) -> None:
    assert before.geometry == after.geometry
    with (
        Image.open(BytesIO(before.image_png)) as old_image,
        Image.open(BytesIO(after.image_png)) as new_image,
    ):
        old = old_image.convert("RGB")
        new = new_image.convert("RGB")
        # Ignore only the synthetic repaint marker and its resize filter fringe.
        old.paste((0, 0, 0), (0, 0, 3, 3))
        new.paste((0, 0, 0), (0, 0, 3, 3))
        assert ImageChops.difference(old, new).getbbox() is None


async def _set_setting(episode: TaskEpisode, desired: bool) -> None:
    if (await episode.snapshot_state()).draft_enabled != desired:
        await _click(episode, "#setting-toggle")
    await _click(episode, "#setting-save")


async def _wizard(
    episode: TaskEpisode, profile: str, *, exercise_validation: bool = False
) -> None:
    if exercise_validation:
        before = await episode.snapshot_state()
        await _click(episode, "#wizard-next")
        invalid = await episode.snapshot_state()
        assert invalid.screen == "wizard-profile"
        assert invalid.validation_errors == before.validation_errors + 1
        assert (await episode.grade()).status == "in_progress"
    await _click(episode, f"#profile-{profile}")
    await _click(episode, "#wizard-next")
    if exercise_validation:
        await _click(episode, "#wizard-back")
        assert (await episode.snapshot_state()).screen == "wizard-profile"
        await _click(episode, "#wizard-next")
        before = await episode.snapshot_state()
        await _click(episode, "#wizard-next")
        invalid = await episode.snapshot_state()
        assert invalid.screen == "wizard-options"
        assert invalid.validation_errors == before.validation_errors + 1
        assert not invalid.wizard_finished
        assert (await episode.grade()).status == "in_progress"
    await _click(episode, "#wizard-consent")
    # Native keyboard navigation activates Next from the consent checkbox.
    await _key(episode, "TAB")
    await _key(episode, "TAB")
    await _key(episode, "ENTER")
    assert (await episode.snapshot_state()).screen == "wizard-review"
    assert (await episode.grade()).status == "in_progress"
    if exercise_validation:
        await _click(episode, "#wizard-back")
        assert (await episode.snapshot_state()).consent
        await _click(episode, "#wizard-next")
    await _click(episode, "#wizard-finish")


async def _installation(episode: TaskEpisode, disk: str) -> None:
    await _click(episode, f"#install-{disk}")
    await _click(episode, "#install-next")
    assert (await episode.snapshot_state()).screen == "install-review"
    assert (await episode.grade()).status == "in_progress"
    await _click(episode, "#install-write")
    assert not (await episode.snapshot_state()).installation_written
    await _click(episode, "#install-confirm")
    await _click(episode, "#install-write")
    written = await episode.snapshot_state()
    assert written.screen == "install-complete"
    assert written.installation_written and not written.installation_booted
    assert (await episode.grade()).status != "succeeded"
    status_bounds = await _region(episode, "#task-status")
    before_reboot = await episode.backend.observe()
    completion_heading = await episode._session.page.locator(
        "#screen-title"
    ).text_content()
    await _click(episode, "#install-reboot")
    assert (await episode.grade()).status != "succeeded"
    assert await episode.service_lifecycle()
    booted = await episode.snapshot_state()
    assert booted.screen == "install-booted" and booted.installation_booted
    assert written.installation_written_boot is not None
    assert booted.boots > written.installation_written_boot
    assert await episode._session.page.locator("#screen-title").text_content() == (
        completion_heading
    )
    _assert_region_changed(
        before_reboot, await episode.backend.observe(), status_bounds
    )


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("variant", VARIANTS)
def test_manifest_projection_excludes_fixture_and_oracle_configuration(
    kind: TaskKind, variant: TaskVariant
) -> None:
    spec = task_spec(kind, seed=73, variant=variant)
    assert TaskSpec.model_validate_json(spec.model_dump_json()) == spec
    public = spec.manifest.agent_task()
    assert set(public.model_dump()) == {
        "schema_version",
        "task_id",
        "goal",
        "allowed_actions",
        "budgets",
    }
    assert AgentTask.model_validate_json(public.model_dump_json()) == public
    prompt = public.model_dump_json()
    for hidden in (
        "success_oracle_ref",
        "setup_ref",
        "reset_ref",
        "faults",
        "target_enabled",
        "target_profile",
        "target_boot",
        "target_disk",
        "heldout-console",
        "dev-classic",
    ):
        assert hidden not in prompt
    assert public.goal
    assert spec.manifest.success_oracle_ref not in prompt
    assert spec.manifest.setup_ref not in prompt
    assert spec.manifest.reset_ref not in prompt


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("variant", VARIANTS)
def test_all_task_paths_use_real_hid_images_and_deterministic_reset(
    kind: TaskKind, variant: TaskVariant
) -> None:
    async def scenario() -> None:
        spec = task_spec(kind, seed=11, variant=variant)
        async with open_task(spec) as episode:
            assert episode.agent_task() == spec.manifest.agent_task()
            assert {
                name for name in dir(episode.backend) if not name.startswith("_")
            } == {
                "status",
                "observe",
                "send",
            }
            initial = await episode.snapshot_state()
            initial_frame = await episode.backend.observe()
            assert_preview_image(initial_frame)
            assert initial_frame.capture.liveness == "verified"
            assert initial_frame.capture.provenance == "adapter"
            assert (await episode.grade()).status == "in_progress"
            assert not await episode.service_lifecycle()
            status_bounds = await _region(episode, "#task-status")
            if kind == "persist-setting":
                await _key(episode, "TAB")
                await _key(episode, "SPACE")
                assert (await episode.snapshot_state()).draft_enabled is not (
                    initial.draft_enabled
                )
                await _set_setting(episode, spec.fixture.target_enabled)
                saved = await episode.snapshot_state()
                assert saved.setting_saved and saved.boots == 0
                assert (await episode.grade()).status == "in_progress"
                before_reboot = await episode.backend.observe()
                await _click(episode, "#setting-reboot")
                assert (await episode.grade()).status == "in_progress"
                assert await episode.service_lifecycle()
                stale = await episode.backend.send(
                    _action(before_reboot, KeyPress(key="ESC"))
                )
                assert stale.error is not None
                assert stale.error.code == "stale_connection"
                final = await episode.snapshot_state()
                assert final.saved_enabled == spec.fixture.target_enabled
                assert final.setting_saved_boot is not None
                assert final.boots > final.setting_saved_boot
            elif kind == "setup-wizard":
                await _wizard(
                    episode, spec.fixture.target_profile, exercise_validation=True
                )
                final = await episode.snapshot_state()
                assert final.wizard_finished and final.wizard_reviewed
                assert final.profile == spec.fixture.target_profile and final.consent
            elif kind == "boot-entry":
                await _click(episode, f"#boot-{spec.fixture.target_boot}")
                assert (await episode.grade()).status == "in_progress"
                await _click(episode, "#boot-launch")
                final = await episode.snapshot_state()
                assert final.screen == "boot-installer"
                assert final.boot_choice == spec.fixture.target_boot
            else:
                await _installation(episode, spec.fixture.target_disk)
            assert (await episode.grade()).status == "succeeded"
            _assert_region_changed(
                initial_frame, await episode.backend.observe(), status_bounds
            )
            assert not await episode.service_lifecycle()
            terminal = await episode.grade()
            await _key(episode, "ESC")
            assert await episode.grade() == terminal
            previous_generation = (await episode.backend.status()).connection_generation
            await episode.reset()
            assert await episode.snapshot_state() == initial
            assert (await episode.grade()).status == "in_progress"
            reset_frame = await episode.backend.observe()
            assert reset_frame.connection_generation == previous_generation + 1
            _assert_same_scene(initial_frame, reset_frame)

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", KINDS)
def test_wrong_completed_choices_fail_and_timeout_results_latch(kind: TaskKind) -> None:
    async def scenario() -> None:
        spec = task_spec(kind, seed=2, variant="heldout-console")
        clock = [100.0]
        async with open_task(spec, clock=lambda: clock[0]) as episode:
            if kind == "persist-setting":
                await _set_setting(episode, not spec.fixture.target_enabled)
                assert (await episode.grade()).status == "in_progress"
                await _click(episode, "#setting-reboot")
                assert await episode.service_lifecycle()
            elif kind == "setup-wizard":
                wrong = (
                    "secure"
                    if spec.fixture.target_profile == "standard"
                    else "standard"
                )
                await _wizard(episode, wrong)
            elif kind == "boot-entry":
                wrong = (
                    "installer-b"
                    if spec.fixture.target_boot == "installer-a"
                    else "installer-a"
                )
                await _click(episode, f"#boot-{wrong}")
                await _click(episode, "#boot-launch")
                # Both entries reach the same installer-looking screen. The
                # independently graded entry identity still has to be correct.
                assert (await episode.snapshot_state()).screen == "boot-installer"
            else:
                wrong = "disk-b" if spec.fixture.target_disk == "disk-a" else "disk-a"
                await _installation(episode, wrong)
            failed = await episode.grade()
            assert failed.status == "failed" and failed.reason
            clock[0] += spec.manifest.budgets.max_duration_seconds + 1
            assert await episode.grade() == failed
            await episode.reset()
            assert (await episode.grade()).status == "in_progress"
            clock[0] += spec.manifest.budgets.max_duration_seconds
            timed_out = await episode.grade()
            assert timed_out.status == "timed_out" and timed_out.reason
            deadline_clock = clock[0]
            clock[0] = 0.0
            await _key(episode, "ESC")
            assert await episode.grade() == timed_out
            clock[0] = deadline_clock + 1.0
            await episode.reset()
            assert (await episode.grade()).status == "in_progress"

    asyncio.run(scenario())


class _ClaimingModel:
    """A model may claim success in prose, but the oracle never consumes it."""

    def __init__(self) -> None:
        self.seen: AgentTask | None = None

    async def propose(
        self, *, task: AgentTask, observation: Observation
    ) -> ActionProposal:
        self.seen = task
        assert_preview_image(observation)
        return ActionProposal(
            operation=KeyPress(key="ESC"),
            risk="low",
            expected_postcondition="done; task completed successfully",
        )


def test_model_done_claim_and_accepted_dispatch_do_not_grade_success() -> None:
    async def scenario() -> None:
        async with open_task(task_spec("setup-wizard", seed=3)) as episode:
            model = _ClaimingModel()
            step = await execute_step(
                task=episode.agent_task(),
                backend=episode.backend,
                model=model,
                run_id="claimed-done",
                action_id="claim",
            )
            assert model.seen == episode.manifest.agent_task()
            assert isinstance(model.seen, AgentTask)
            assert (
                step.action.expected_postcondition
                == "done; task completed successfully"
            )
            assert step.acknowledgement.status == "accepted"
            assert step.acknowledgement.application == "unknown"
            assert step.after is not None
            assert (await episode.grade()).status == "in_progress"
            state = await episode.snapshot_state()
            assert state.screen == "wizard-profile" and not state.wizard_finished

    asyncio.run(scenario())


def test_variant_layout_content_and_seed_reset_are_reproducible() -> None:
    async def scenario() -> None:
        scenes: list[Observation] = []
        control_boxes: list[tuple[float, float, float, float]] = []
        labels: list[str | None] = []
        for variant in VARIANTS:
            spec = task_spec("boot-entry", seed=18, variant=variant)
            async with open_task(spec) as episode:
                initial = await episode.snapshot_state()
                initial_frame = await episode.backend.observe()
                scenes.append(initial_frame)
                box = await episode._session.page.locator(
                    "#boot-installer-a"
                ).bounding_box()
                assert box is not None
                control_boxes.append((box["x"], box["y"], box["width"], box["height"]))
                labels.append(
                    await episode._session.page.locator(
                        "#boot-installer-a"
                    ).text_content()
                )
                await _click(episode, "#boot-local")
                await episode.reset()
                assert await episode.snapshot_state() == initial
                _assert_same_scene(initial_frame, await episode.backend.observe())
                alternate = task_spec("boot-entry", seed=19, variant=variant)
                await episode.reset(alternate)
                assert (await episode.snapshot_state()).seed == 19
                assert episode.spec == alternate
                assert episode.agent_task() == alternate.manifest.agent_task()
                assert alternate.fixture.target_boot != spec.fixture.target_boot
                await episode.reset(spec)
                assert await episode.snapshot_state() == initial
                _assert_same_scene(initial_frame, await episode.backend.observe())
        assert labels[0] != labels[1]
        assert control_boxes[0] != control_boxes[1]
        _assert_region_changed(scenes[0], scenes[1], (3, 3, 317, 237))

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["kind", "variant", "seed"])
def test_invalid_task_spec_is_rejected(field: str) -> None:
    data = task_spec("persist-setting").model_dump()
    data[field] = {"kind": "unknown", "variant": "not-a-variant", "seed": -1}[field]
    with pytest.raises(ValidationError):
        TaskSpec.model_validate(data)
