"""Seed variation changes required HID, not just private catalog values.

These are evaluator-scripted paths through public images/HID, not evidence of
learned-policy generalization. DOM reads route visible controls in test code;
neither configuration nor these reads become a model operation.
"""

import asyncio

import pytest

from collider_kvm.simulator.tasks import (
    TASK_KINDS,
    TASK_VARIANTS,
    TaskEpisode,
    TaskKind,
    TaskVariant,
    open_task,
    task_spec,
)
from tests.backend_harness import assert_preview_image
from tests.test_simulator_tasks import _click


async def _finish(episode: TaskEpisode, first_control: str | None) -> str:
    """Complete a UI path using an already chosen toggle/choice control."""
    if first_control is not None:
        await _click(episode, first_control)
    kind = episode.spec.kind
    controls: tuple[str, ...]
    if kind == "persist-setting":
        controls = ("#setting-save", "#setting-reboot")
    elif kind == "setup-wizard":
        controls = (
            "#wizard-next",
            "#wizard-consent",
            "#wizard-next",
            "#wizard-finish",
        )
    elif kind == "boot-entry":
        controls = ("#boot-launch",)
    else:
        controls = (
            "#install-next",
            "#install-confirm",
            "#install-write",
            "#install-reboot",
        )
    for selector in controls:
        await _click(episode, selector)
        await episode.service_lifecycle()
    assert_preview_image(await episode.backend.observe())
    return (await episode.grade()).status


async def _goal_choice(episode: TaskEpisode) -> tuple[str, int]:
    """Match the projected user's goal to a visible label, without oracle data."""
    goal = episode.agent_task().goal
    labels = await episode._session.page.locator(".choices button").all_text_contents()
    requested = [index for index, label in enumerate(labels, start=1) if label in goal]
    assert len(requested) == 1, (goal, labels)
    position = requested[0]
    return f".choices button:nth-of-type({position})", position


@pytest.mark.parametrize("kind", TASK_KINDS)
@pytest.mark.parametrize("variant", TASK_VARIANTS)
def test_goal_directed_paths_succeed_while_goal_blind_shortcuts_fail(
    kind: TaskKind, variant: TaskVariant
) -> None:
    async def scenario() -> None:
        # Setting: both requested values × both initial values. Other tasks:
        # both requested semantic choices × both orders. Irrelevant seed bits
        # need not duplicate the exact same visible interaction here.
        seeds = (0, 1, 4, 5) if kind == "persist-setting" else (0, 1, 2, 3)
        positions = (1, 2, 3) if kind == "boot-entry" else (1, 2)
        blind_results: dict[str, list[str]] = {}
        visible_pairs: set[tuple[object, object]] = set()
        async with open_task(task_spec(kind, variant=variant)) as episode:
            for seed in seeds:
                spec = task_spec(kind, seed=seed, variant=variant)
                await episode.reset(spec)
                if kind == "persist-setting":
                    desired = " to enabled," in episode.agent_task().goal
                    initial = await episode._session.page.locator(
                        "#setting-toggle"
                    ).is_checked()
                    visible_pairs.add((desired, initial))
                    control = "#setting-toggle" if initial != desired else None
                    strategies: tuple[tuple[str, str | None], ...] = (
                        ("always-toggle", "#setting-toggle"),
                        ("never-toggle", None),
                    )
                else:
                    control, _ = await _goal_choice(episode)
                    goal = episode.agent_task().goal
                    labels = tuple(
                        await episode._session.page.locator(
                            ".choices button"
                        ).all_text_contents()
                    )
                    visible_pairs.add((goal, labels))
                    strategies = tuple(
                        (
                            f"fixed-position-{index}",
                            f".choices button:nth-of-type({index})",
                        )
                        for index in positions
                    )
                assert await _finish(episode, control) == "succeeded", (kind, seed)
                for name, blind_control in strategies:
                    await episode.reset(spec)
                    verdict = await _finish(episode, blind_control)
                    blind_results.setdefault(name, []).append(verdict)
            # Observe the full Cartesian product in actual UI paths, not merely
            # in the implementation formula. Boot has a third local distractor;
            # reversing its list puts installer-a at positions 1 and 3 and
            # installer-b at position 2. Both full list orders and requested
            # entries must occur, even though installer-b stays in the middle.
            assert len(visible_pairs) == 4
            for name, verdicts in blind_results.items():
                assert "failed" in verdicts, (name, verdicts)
                assert "succeeded" in verdicts, (name, verdicts)

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", TASK_VARIANTS)
def test_uint32_boundary_seed_agrees_with_fixture_and_goal_directed_hid(
    variant: TaskVariant,
) -> None:
    async def scenario() -> None:
        # The high bit must not become a signed JS seed or change the low-bit
        # components. Validate both Python/JS catalog agreement at the maximum
        # accepted seed and a complete HID path for every task kind.
        async with open_task(task_spec("persist-setting", variant=variant)) as episode:
            for kind in TASK_KINDS:
                await episode.reset(task_spec(kind, seed=0xFFFFFFFF, variant=variant))
                assert (await episode.snapshot_state()).seed == 0xFFFFFFFF
                if kind == "persist-setting":
                    assert " to disabled," in episode.agent_task().goal
                    assert await episode._session.page.locator(
                        "#setting-toggle"
                    ).is_checked()
                    control = "#setting-toggle"
                else:
                    control, _ = await _goal_choice(episode)
                assert await _finish(episode, control) == "succeeded"

    asyncio.run(scenario())
