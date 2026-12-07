"""Snapshot validation preserves exactly representable private fixture history."""

import asyncio

import pytest
from playwright.async_api import Error as PlaywrightError
from pydantic import ValidationError

from collider_kvm.contracts import CoordinateTransform, Dimensions
from collider_kvm.simulator import SavedSimulatorState, open_simulator
from collider_kvm.simulator.session import BrowserSession
from collider_kvm.simulator.state import PointerState

MAX_SAFE_INTEGER = 2**53 - 1
HUGE_KEY = "x" * (6 * 1024 * 1024)


def saved_state() -> SavedSimulatorState:
    return SavedSimulatorState(
        seed=19,
        enabled=True,
        counter=5,
        boots=2,
        last_pointer=PointerState(x=639, y=479),
        last_key="TAB",
    )


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize(
    "value",
    [-1, True, False, 1.0, "1", None, MAX_SAFE_INTEGER + 1, 10**30],
    ids=["negative", "true", "false", "float", "string", "null", "unsafe", "huge"],
)
def test_pointer_requires_nonnegative_javascript_safe_integer(
    axis: str, value: object
) -> None:
    pointer: dict[str, object] = {"x": 0, "y": 0}
    pointer[axis] = value
    with pytest.raises(ValidationError):
        PointerState.model_validate(pointer)
    payload = saved_state().model_dump() | {"last_pointer": pointer}
    with pytest.raises(ValidationError):
        SavedSimulatorState.model_validate(payload)


@pytest.mark.parametrize(
    "pointer",
    [{}, {"x": 0}, {"x": 0, "y": 0, "z": 0}, [], "pointer", True],
)
def test_malformed_pointer_snapshots_are_rejected(pointer: object) -> None:
    with pytest.raises(ValidationError):
        SavedSimulatorState.model_validate(
            saved_state().model_dump() | {"last_pointer": pointer}
        )


@pytest.mark.parametrize(
    "key",
    [
        "",
        "Enter",
        "SPACE\n",
        "CTRL",
        True,
        1,
        [],
        {},
        pytest.param(HUGE_KEY, id="quota-sized-string"),
    ],
)
def test_last_key_accepts_only_advertised_canonical_keys(key: object) -> None:
    with pytest.raises(ValidationError):
        SavedSimulatorState.model_validate(
            saved_state().model_dump() | {"last_key": key}
        )


@pytest.mark.parametrize("key", ["ENTER", "SPACE", "ESC", "TAB", None])
def test_valid_key_and_safe_pointer_json_roundtrip(key: str | None) -> None:
    snapshot = SavedSimulatorState.model_validate(
        saved_state().model_dump()
        | {
            "last_pointer": {"x": MAX_SAFE_INTEGER, "y": 0},
            "last_key": key,
        }
    )
    assert (
        SavedSimulatorState.model_validate_json(snapshot.model_dump_json()) == snapshot
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"last_pointer": PointerState(x=0, y=0).model_copy(update={"x": -1})},
        {
            "last_pointer": PointerState(x=0, y=0).model_copy(
                update={"y": MAX_SAFE_INTEGER + 1}
            )
        },
        {"last_key": "Enter"},
        pytest.param({"last_key": HUGE_KEY}, id="quota-sized-key"),
    ],
)
def test_unsafe_snapshot_copies_are_rejected_before_browser_start(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object]
) -> None:
    async def forbidden_start(
        self: BrowserSession, *, seed: int, saved_state: SavedSimulatorState | None
    ) -> None:
        raise AssertionError("invalid snapshot reached browser startup")

    monkeypatch.setattr(BrowserSession, "start", forbidden_start)
    unsafe = saved_state().model_copy(update=overrides)

    async def scenario() -> None:
        with pytest.raises(ValidationError):
            async with open_simulator(saved_state=unsafe):
                raise AssertionError("invalid snapshot opened a simulator")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "pointer",
    [
        PointerState(x=MAX_SAFE_INTEGER, y=MAX_SAFE_INTEGER),
        PointerState(x=639, y=479),
    ],
    ids=["maximum-safe-coordinates", "history-from-larger-viewport"],
)
def test_restored_pointer_roundtrips_independently_of_smaller_viewport(
    pointer: PointerState,
) -> None:
    snapshot = SavedSimulatorState.model_validate(
        saved_state().model_dump() | {"last_pointer": pointer}
    )
    geometry = CoordinateTransform(
        native=Dimensions(width=3, height=2),
        preview=Dimensions(width=2, height=1),
    )

    async def scenario() -> None:
        async with open_simulator(saved_state=snapshot, geometry=geometry) as sim:
            assert await sim.snapshot_state() == snapshot
            await sim.backend.observe()
            encoded = (await sim.save_state()).model_dump_json()
            assert SavedSimulatorState.model_validate_json(encoded) == snapshot

    asyncio.run(scenario())


def test_fixture_restore_mirrors_pointer_and_key_validation_without_mutation() -> None:
    async def scenario() -> None:
        async with open_simulator(saved_state=saved_state()) as sim:
            original = await sim.snapshot_state()
            for overrides in (
                {"last_pointer": {"x": -1, "y": 0}},
                {"last_pointer": {"x": 0, "y": MAX_SAFE_INTEGER + 1}},
                {"last_pointer": {"x": True, "y": 0}},
                {"last_pointer": {"x": 0, "y": 1.5}},
                {"last_key": "Enter"},
                {"last_key": HUGE_KEY},
            ):
                with pytest.raises(PlaywrightError, match="Invalid fixture"):
                    await sim._session.page.evaluate(
                        "snapshot => window.fixture.restore(snapshot)",
                        original.model_dump() | overrides,
                    )
                assert await sim.snapshot_state() == original

    asyncio.run(scenario())
