"""Portable v1 record invariants, independent of any backend implementation."""

from datetime import UTC, datetime, timedelta, timezone
from itertools import product

import pytest
from pydantic import ValidationError

from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionProposal,
    Capabilities,
    CaptureMetadata,
    CoordinateTransform,
    Dimensions,
    KeyPress,
    MediaEject,
    MediaMount,
    Observation,
    Operation,
    Point,
    PointerClick,
    PointerMove,
    Power,
    ReleaseAll,
    Scroll,
)
from collider_kvm.contracts.base import ContractModel

NOW = datetime(2026, 10, 21, 12, tzinfo=UTC)


def observation() -> Observation:
    return Observation(
        observation_id="frame-1",
        target_id="target-1",
        connection_generation=1,
        received_at=NOW,
        capture=CaptureMetadata(provenance="adapter"),
        geometry=CoordinateTransform(
            native=Dimensions(width=1920, height=1080),
            preview=Dimensions(width=640, height=360),
        ),
        image_ref="sha256:example",
        image_png=b"\x89PNG\r\n\x1a\n\xff\x00",
    )


def action(operation: Operation) -> Action:
    return Action(
        run_id="run-1",
        action_id="action-1",
        target_id="target-1",
        observation_id="frame-1",
        connection_generation=1,
        operation=operation,
        risk=(
            "consequential"
            if isinstance(operation, (MediaMount, MediaEject, Power))
            else "low"
        ),
    )


OPERATIONS: tuple[Operation, ...] = (
    KeyPress(key="Enter", modifiers=("Control",)),
    PointerMove(point=Point(space="preview", x=0, y=0)),
    PointerClick(point=Point(space="native", x=1919, y=1079), button="right"),
    Scroll(delta_x=-2, delta_y=3),
    ReleaseAll(),
    MediaMount(media_ref="media:installer"),
    MediaEject(),
    Power(operation="reset"),
)


@pytest.mark.parametrize("operation", OPERATIONS, ids=lambda op: op.kind)
def test_each_action_json_roundtrip_preserves_discriminator(
    operation: Operation,
) -> None:
    original = action(operation)
    restored = Action.model_validate_json(original.model_dump_json())
    assert restored == original
    assert type(restored.operation) is type(operation)


def test_observation_json_roundtrip_preserves_binary_and_aware_time() -> None:
    original = observation()
    restored = Observation.model_validate_json(original.model_dump_json())
    assert restored == original
    assert restored.image_png == original.image_png
    assert restored.received_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "model",
    [observation(), *(action(operation) for operation in OPERATIONS)],
)
def test_schema_version_mismatches_and_extra_fields_are_rejected(
    model: ContractModel,
) -> None:
    for invalid in ("2.0", "1.1", "1", 1, None):
        payload = model.model_dump()
        payload["schema_version"] = invalid
        with pytest.raises(ValidationError):
            type(model).model_validate(payload)
    payload = model.model_dump()
    payload["transport_magic_offset"] = 5
    with pytest.raises(ValidationError):
        type(model).model_validate(payload)


def test_nested_schema_version_mismatch_is_rejected() -> None:
    payload = observation().model_dump()
    payload["geometry"]["native"]["schema_version"] = "2.0"
    with pytest.raises(ValidationError):
        Observation.model_validate(payload)
    proposal = action(OPERATIONS[0]).model_dump()
    proposal["operation"]["schema_version"] = "2.0"
    with pytest.raises(ValidationError):
        Action.model_validate(proposal)


@pytest.mark.parametrize("value", [-1, True, False, 1.0, "1"])
@pytest.mark.parametrize("axis", ["x", "y"])
def test_points_require_nonnegative_integer_pixel_indices(
    axis: str, value: object
) -> None:
    payload: dict[str, object] = {"space": "preview", "x": 0, "y": 0}
    payload[axis] = value
    with pytest.raises(ValidationError):
        Point.model_validate(payload)


@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1"])
def test_dimensions_require_positive_integers(value: object) -> None:
    with pytest.raises(ValidationError):
        Dimensions.model_validate({"width": value, "height": 1})


@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1"])
def test_connection_generation_requires_positive_integer(value: object) -> None:
    for original in (observation(), action(OPERATIONS[0])):
        payload = original.model_dump()
        payload["connection_generation"] = value
        with pytest.raises(ValidationError):
            type(original).model_validate(payload)


@pytest.mark.parametrize(
    ("native", "preview", "pixel", "expected"),
    [
        ((1920, 1080), (640, 360), (0, 0), (1, 1)),
        ((1920, 1080), (640, 360), (639, 359), (1918, 1078)),
        ((1, 1), (7, 9), (6, 8), (0, 0)),
        ((7, 9), (1, 1), (0, 0), (3, 4)),
        ((8, 3), (2, 6), (0, 0), (2, 0)),
        ((8, 3), (2, 6), (1, 5), (6, 2)),
        ((2, 6), (8, 3), (7, 2), (1, 5)),
        ((5, 7), (5, 7), (4, 6), (4, 6)),
    ],
)
def test_resize_maps_pixel_centers_without_corner_stretching(
    native: tuple[int, int],
    preview: tuple[int, int],
    pixel: tuple[int, int],
    expected: tuple[int, int],
) -> None:
    transform = CoordinateTransform(
        native=Dimensions(width=native[0], height=native[1]),
        preview=Dimensions(width=preview[0], height=preview[1]),
    )
    result = transform.to_native(Point(space="preview", x=pixel[0], y=pixel[1]))
    assert result == Point(space="native", x=expected[0], y=expected[1])


def test_resize_range_and_monotonicity_for_small_dimensions() -> None:
    for native_size, preview_size in product(range(1, 17), repeat=2):
        transform = CoordinateTransform(
            native=Dimensions(width=native_size, height=preview_size),
            preview=Dimensions(width=preview_size, height=native_size),
        )
        xs = [
            transform.to_native(Point(space="preview", x=x, y=0)).x
            for x in range(preview_size)
        ]
        ys = [
            transform.to_native(Point(space="preview", x=0, y=y)).y
            for y in range(native_size)
        ]
        assert xs == sorted(xs)
        assert ys == sorted(ys)
        assert all(0 <= x < native_size for x in xs)
        assert all(0 <= y < preview_size for y in ys)
        assert xs == [
            ((2 * x + 1) * native_size) // (2 * preview_size)
            for x in range(preview_size)
        ]


@pytest.mark.parametrize("space", ["native", "preview"])
def test_coordinate_upper_bound_requires_geometry_and_is_exclusive(space: str) -> None:
    transform = observation().geometry
    dimensions = transform.native if space == "native" else transform.preview
    for x, y in ((dimensions.width, 0), (0, dimensions.height)):
        point = Point.model_validate({"space": space, "x": x, "y": y})
        with pytest.raises(ValueError, match="outside"):
            transform.to_native(point)


def test_native_coordinates_are_identity_and_transform_is_full_frame_only() -> None:
    transform = observation().geometry
    point = Point(space="native", x=1919, y=1079)
    assert transform.to_native(point) == point
    for extra in ({"crop_left": 1}, {"rotation": 90}, {"kind": "padded_resize"}):
        with pytest.raises(ValidationError):
            CoordinateTransform.model_validate(transform.model_dump() | extra)


@pytest.mark.parametrize("field", ["received_at", "captured_at"])
def test_observation_timestamps_reject_naive_datetime(field: str) -> None:
    payload = observation().model_dump()
    if field == "received_at":
        payload[field] = NOW.replace(tzinfo=None)
    else:
        payload["capture"][field] = NOW.replace(tzinfo=None)
    with pytest.raises(ValidationError):
        Observation.model_validate(payload)


@pytest.mark.parametrize("clock", ["device", "unknown"])
def test_device_and_unknown_capture_clocks_are_not_compared_to_host(clock: str) -> None:
    payload = observation().model_dump()
    payload["capture"].update(captured_at=NOW + timedelta(days=10), clock=clock)
    captured_at = Observation.model_validate(payload).capture.captured_at
    assert captured_at is not None
    assert captured_at > NOW


def test_host_capture_clock_is_compared_by_instant_including_timezone() -> None:
    payload = observation().model_dump()
    same_instant = NOW.astimezone(timezone(timedelta(hours=-7)))
    payload["capture"].update(captured_at=same_instant, clock="host")
    assert Observation.model_validate(payload).capture.captured_at == NOW
    payload["capture"]["captured_at"] = NOW + timedelta(microseconds=1)
    with pytest.raises(ValidationError, match="cannot follow receipt"):
        Observation.model_validate(payload)


@pytest.mark.parametrize("clock", ["host", "device"])
def test_named_capture_clock_requires_a_timestamp(clock: str) -> None:
    with pytest.raises(ValidationError, match="capture timestamp"):
        CaptureMetadata.model_validate({"provenance": "device", "clock": clock})


def test_fresh_observation_and_changed_image_do_not_establish_liveness() -> None:
    first = observation()
    payload = first.model_dump()
    payload.update(
        observation_id="frame-new", image_ref="sha256:different", image_png=b"new"
    )
    payload["capture"]["source_frame_id"] = "new-device-frame-id"
    second = Observation.model_validate(payload)
    assert first.capture.liveness == second.capture.liveness == "unknown"
    assert second.capture.liveness_evidence is None


@pytest.mark.parametrize("liveness", ["verified", "stale"])
def test_known_liveness_requires_explicit_evidence(liveness: str) -> None:
    payload: dict[str, object] = {"provenance": "adapter", "liveness": liveness}
    with pytest.raises(ValidationError, match="independent evidence"):
        CaptureMetadata.model_validate(payload)
    payload["liveness_evidence"] = "Independent target animation counter advanced"
    assert CaptureMetadata.model_validate(payload).liveness == liveness


@pytest.mark.parametrize(
    "operation",
    [
        {"kind": "key_press", "key": "Enter", "point": {"x": 0, "y": 0}},
        {"kind": "pointer_click", "key": "Enter"},
        {
            "kind": "pointer_click",
            "point": {"space": "preview", "x": 0, "y": 0},
            "button": "fourth",
        },
        {"kind": "release_all", "operation": "reset"},
        {"kind": "power", "operation": "toggle"},
        {"kind": "key_press", "key": "Enter", "modifiers": ("Control", "Control")},
        {"kind": "key_press", "key": "Control", "modifiers": ("Control",)},
        {"kind": "key_press", "key": ""},
        {"kind": "scroll", "delta_x": 0, "delta_y": 0},
        {"kind": "scroll", "delta_y": True},
        {"kind": "scroll", "delta_y": 101},
        {"kind": "scroll", "delta_x": -101},
        {"kind": "drag", "point": {"space": "preview", "x": 0, "y": 0}},
    ],
)
def test_invalid_or_combined_operations_are_rejected(
    operation: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        ActionProposal.model_validate({"operation": operation, "risk": "low"})


@pytest.mark.parametrize(
    "operation", [MediaMount(media_ref="m"), MediaEject(), Power(operation="off")]
)
def test_media_and_power_require_consequential_risk(operation: Operation) -> None:
    with pytest.raises(ValidationError, match="consequential"):
        ActionProposal(operation=operation, risk="low")


@pytest.mark.parametrize(
    "timeout", [0.0, -1.0, 300.1, float("inf"), float("nan"), True, "10"]
)
def test_invalid_action_timeouts_are_rejected(timeout: object) -> None:
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(
            {
                "operation": {"kind": "release_all"},
                "risk": "low",
                "timeout_seconds": timeout,
            }
        )


@pytest.mark.parametrize("status", ["applied", "accepted", "rejected", "uncertain"])
@pytest.mark.parametrize("application", ["applied", "not_applied", "unknown"])
@pytest.mark.parametrize(
    "error_code", [None, "invalid_action", "timeout", "transport_error"]
)
def test_acknowledgement_outcome_consistency_and_roundtrip(
    status: str, application: str, error_code: str | None
) -> None:
    payload: dict[str, object] = {
        "run_id": "run-1",
        "action_id": "action-1",
        "target_id": "target-1",
        "connection_generation": 1,
        "acknowledged_at": NOW,
        "status": status,
        "application": application,
        "error": None
        if error_code is None
        else {"code": error_code, "message": "evidence"},
    }
    valid = (
        (status, application, error_code)
        in {
            ("applied", "applied", None),
            ("accepted", "unknown", None),
            ("rejected", "not_applied", "invalid_action"),
        }
        or status == "uncertain"
        and application == "unknown"
        and error_code is not None
    )
    if not valid:
        with pytest.raises(ValidationError):
            Acknowledgement.model_validate(payload)
        return
    ack = Acknowledgement.model_validate(payload)
    assert Acknowledgement.model_validate_json(ack.model_dump_json()) == ack
    for invalid in ("2.0", 1):
        with pytest.raises(ValidationError):
            Acknowledgement.model_validate(payload | {"schema_version": invalid})
    with pytest.raises(ValidationError):
        Acknowledgement.model_validate(
            payload | {"acknowledged_at": NOW.replace(tzinfo=None)}
        )


def test_optional_capabilities_default_to_unsupported_and_are_independent() -> None:
    empty = Capabilities()
    assert not any(empty.supports(action(operation)) for operation in OPERATIONS)
    mount_only = Capabilities(media_mount=True)
    assert mount_only.supports(action(MediaMount(media_ref="installer")))
    assert not mount_only.supports(action(MediaEject()))
    reset_only = Capabilities(power_operations=("reset",))
    assert reset_only.supports(action(Power(operation="reset")))
    assert not reset_only.supports(action(Power(operation="on")))
    assert not reset_only.supports(action(Power(operation="off")))
    assert not reset_only.supports(action(MediaMount(media_ref="installer")))


def test_keyboard_capability_requires_every_chord_key() -> None:
    chord = action(KeyPress(key="Enter", modifiers=("Control", "Shift")))
    assert not Capabilities(key_codes=("Enter", "Control", "Shift")).supports(chord)
    assert not Capabilities(key_codes=("Enter",), modifier_codes=("Control",)).supports(
        chord
    )
    assert Capabilities(
        key_codes=("Enter",), modifier_codes=("Control", "Shift")
    ).supports(chord)
    assert not Capabilities(modifier_codes=("Control", "Shift")).supports(chord)


@pytest.mark.parametrize(
    "payload",
    [
        {"key_codes": ("Enter", "Enter")},
        {"modifier_codes": ("Control", "Control")},
        {"power_operations": ("on", "on")},
        {"power_operations": ("toggle",)},
        {"media_mount": 1},
        {"pointer_click": "true"},
        {"media": True},
    ],
)
def test_invalid_capability_declarations_are_rejected(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        Capabilities.model_validate(payload)
