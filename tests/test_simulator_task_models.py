"""Private task record boundaries and deadline sampling without browser startup."""

import asyncio
import math
from collections.abc import Callable
from typing import cast

import pytest
from pydantic import BaseModel, ValidationError

from collider_kvm.simulator.session import BrowserSession, default_geometry
from collider_kvm.simulator.state import PointerState
from collider_kvm.simulator.tasks import (
    TASK_KINDS,
    TASK_VARIANTS,
    TaskEpisode,
    TaskGrade,
    TaskSnapshot,
    TaskSpec,
    task_spec,
)


def snapshot() -> TaskSnapshot:
    return TaskSnapshot(
        kind="persist-setting",
        seed=0,
        variant="dev-classic",
        boots=0,
        screen="setting",
        reboot_requested=False,
        draft_enabled=False,
        saved_enabled=False,
        setting_saved=False,
        setting_saved_boot=None,
        profile=None,
        consent=False,
        wizard_reviewed=False,
        wizard_finished=False,
        boot_choice=None,
        boot_destination=None,
        disk_choice=None,
        installation_confirmed=False,
        installation_written=False,
        installation_written_boot=None,
        installation_booted=False,
        validation_errors=0,
        last_pointer=None,
        last_key=None,
    )


@pytest.mark.parametrize(
    "field",
    ["boots", "setting_saved_boot", "installation_written_boot", "validation_errors"],
)
@pytest.mark.parametrize("value", [-1, 2**53, True, 1.5, "1"])
def test_task_snapshot_rejects_non_safe_integer_milestones(
    field: str, value: object
) -> None:
    data = snapshot().model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        TaskSnapshot.model_validate(data)


@pytest.mark.parametrize("value", [-1, 0x100000000, True, 0.5, "1"])
def test_task_snapshot_seed_is_a_strict_uint32(value: object) -> None:
    data = snapshot().model_dump()
    data["seed"] = value
    with pytest.raises(ValidationError):
        TaskSnapshot.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("kind", "unregistered-task"),
        ("variant", "unregistered-layout"),
        ("screen", "claimed-done"),
        ("profile", "administrator"),
        ("boot_choice", "shell"),
        ("boot_destination", "claimed-success"),
        ("disk_choice", "host-disk"),
        ("last_key", "DELETE"),
        ("version", 1),
        ("version", 3),
        ("version", True),
        ("version", 2.0),
        ("version", "2"),
        ("hidden_extra", "unexpected"),
    ],
)
def test_task_snapshot_rejects_unknown_records_and_values(
    field: str, value: object
) -> None:
    data = snapshot().model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        TaskSnapshot.model_validate(data)


def test_task_snapshot_exact_maximum_integers_survive_json_roundtrip() -> None:
    data = snapshot().model_dump()
    for field in (
        "boots",
        "setting_saved_boot",
        "installation_written_boot",
        "validation_errors",
    ):
        data[field] = 2**53 - 1
    data["seed"] = 0xFFFFFFFF
    data["last_pointer"] = {"x": 2**53 - 1, "y": 2**53 - 1}
    data["last_key"] = "ESC"
    accepted = TaskSnapshot.model_validate(data)
    assert TaskSnapshot.model_validate_json(accepted.model_dump_json()) == accepted
    assert accepted.last_pointer == PointerState(x=2**53 - 1, y=2**53 - 1)


def test_task_snapshot_revalidates_unsafe_copied_nested_pointer() -> None:
    data = snapshot().model_dump()
    data["last_pointer"] = PointerState(x=0, y=0).model_copy(update={"x": 2**53})
    with pytest.raises(ValidationError):
        TaskSnapshot.model_validate(data)


def test_all_catalog_entries_roundtrip_without_mutating_public_schema() -> None:
    for kind in TASK_KINDS:
        for variant in TASK_VARIANTS:
            for seed in (0, 1, 0xFFFFFFFF):
                spec = task_spec(kind, seed=seed, variant=variant)
                assert TaskSpec.model_validate_json(spec.model_dump_json()) == spec
                assert spec.manifest.schema_version == "1.0"
                assert spec.manifest.task_version == "simulator-tasks-v2"
                assert spec.manifest.budgets.max_cost_usd == 0.0


@pytest.mark.parametrize(
    "record",
    [
        task_spec("persist-setting"),
        task_spec("persist-setting").fixture,
        snapshot(),
        TaskGrade(status="in_progress", reason="not complete"),
    ],
    ids=["spec", "fixture-config", "snapshot", "grade"],
)
def test_private_task_v1_records_are_rejected_instead_of_migrated(
    record: BaseModel,
) -> None:
    assert record.model_dump()["version"] == 2
    with pytest.raises(ValidationError):
        type(record).model_validate(record.model_dump() | {"version": 1})


@pytest.mark.parametrize("field", ["fixture", "manifest", "seed", "variant"])
def test_catalog_rejects_contradictory_copied_specification(field: str) -> None:
    original = task_spec("persist-setting")
    alternate = task_spec("persist-setting", seed=1, variant="heldout-console")
    forged = original.model_copy(update={field: getattr(alternate, field)})
    with pytest.raises(ValidationError, match="versioned catalog"):
        TaskSpec.model_validate(forged)


def episode(clock: Callable[[], float]) -> TaskEpisode:
    # Constructing a session creates no native browser or network resources.
    session = BrowserSession(default_geometry())
    # These clock-only units deliberately supply a logical availability probe;
    # actual browser/page death is covered by guarded browser regressions.
    pytest.MonkeyPatch().setattr(session, "available", lambda: session.connected)
    return TaskEpisode(session, task_spec("boot-entry"), clock)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, True, "1"])
def test_episode_rejects_non_finite_or_non_numeric_initial_clock(value: object) -> None:
    clock = cast(Callable[[], float], lambda: value)
    with pytest.raises(ValueError, match="finite monotonic"):
        episode(clock)


@pytest.mark.parametrize("next_time", [-1.0, math.nan, math.inf, -math.inf])
def test_grade_rejects_clock_regression_or_non_finite_time(next_time: float) -> None:
    times = iter((0.0, next_time))
    task = episode(lambda: next(times))
    with pytest.raises(ValueError, match="finite monotonic"):
        asyncio.run(task.grade())


def test_deadline_boundary_times_out_without_consulting_target_state() -> None:
    times = iter((0.0, 180.0))
    task = episode(lambda: next(times))
    result = asyncio.run(task.grade())
    assert result.status == "timed_out"
    # No third clock read, nor a browser/page lookup, after the terminal result.
    assert asyncio.run(task.grade()) == result


@pytest.mark.parametrize("latched_timeout", [False, True])
def test_disconnected_grade_precedes_deadline_and_cached_verdict(
    latched_timeout: bool,
) -> None:
    times = iter((0.0, 180.0))
    task = episode(lambda: next(times))
    if latched_timeout:
        assert asyncio.run(task.grade()).status == "timed_out"
    terminal, last_clock = task._terminal, task._last_clock
    task._session.connected = False
    # If sampled, this regressing clock would produce ValueError; a missing
    # browser would also fail if live grading were attempted. Neither is allowed.
    task._clock = lambda: -1.0
    with pytest.raises(ConnectionError, match="disconnected"):
        asyncio.run(task.grade())
    assert (task._terminal, task._last_clock) == (terminal, last_clock)


@pytest.mark.parametrize("operation", ["grade", "reset"])
def test_episode_rechecks_connection_after_waiting_for_session_lock(
    operation: str,
) -> None:
    async def scenario() -> None:
        task = episode(lambda: 0.0)
        initial = (
            task.spec,
            task._session.generation,
            task._deadline,
            task._last_clock,
        )
        async with task._session.lock:
            pending = asyncio.create_task(
                task.grade() if operation == "grade" else task.reset()
            )
            await asyncio.sleep(0)
            assert not pending.done()
            task._session.connected = False
        with pytest.raises(ConnectionError, match="disconnected"):
            await pending
        assert (
            task.spec,
            task._session.generation,
            task._deadline,
            task._last_clock,
        ) == initial

    asyncio.run(scenario())
