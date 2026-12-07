"""Backend protocol and state-dependent validation shared by every adapter."""

from typing import Protocol, Self

from pydantic import Field, model_validator

from collider_kvm.contracts.actions import (
    Acknowledgement,
    Action,
    ActionError,
    ActionKind,
    ErrorCode,
    KeyPress,
    PointerClick,
    PointerMove,
    Power,
    PowerOperation,
)
from collider_kvm.contracts.base import ContractModel, NonEmptyStr, PositiveInt
from collider_kvm.contracts.observations import CoordinateTransform, Observation, Point


class Capabilities(ContractModel):
    """Empty key/power lists and false flags mean unsupported, never unverified yes."""

    key_codes: tuple[NonEmptyStr, ...] = ()
    modifier_codes: tuple[NonEmptyStr, ...] = ()
    max_key_hold_seconds: float = Field(default=0.0, ge=0, lt=300)
    pointer_move: bool = False
    pointer_click: bool = False
    scroll: bool = False
    release_all: bool = False
    media_mount: bool = False
    media_eject: bool = False
    power_operations: tuple[PowerOperation, ...] = ()

    @model_validator(mode="after")
    def distinct_codes(self) -> Self:
        if len(set(self.key_codes)) != len(self.key_codes):
            raise ValueError("key_codes must be distinct")
        if len(set(self.modifier_codes)) != len(self.modifier_codes):
            raise ValueError("modifier_codes must be distinct")
        if len(set(self.power_operations)) != len(self.power_operations):
            raise ValueError("power_operations must be distinct")
        return self

    def supports(self, action: Action) -> bool:
        operation = action.operation
        if isinstance(operation, KeyPress):
            return (
                operation.hold_seconds <= self.max_key_hold_seconds
                and operation.key in self.key_codes
                and all(key in self.modifier_codes for key in operation.modifiers)
            )
        if isinstance(operation, Power):
            return operation.operation in self.power_operations
        flags: dict[ActionKind, bool] = {
            "pointer_move": self.pointer_move,
            "pointer_click": self.pointer_click,
            "scroll": self.scroll,
            "release_all": self.release_all,
            "media_mount": self.media_mount,
            "media_eject": self.media_eject,
        }
        return flags.get(operation.kind, False)


class BackendStatus(ContractModel):
    target_id: NonEmptyStr
    connection_generation: PositiveInt
    connected: bool
    geometry: CoordinateTransform
    capabilities: Capabilities


class ContractViolation(ValueError):
    """Pre-dispatch rejection: validation proved that no I/O should take place."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        self.error = ActionError(code=code, message=message)
        super().__init__(message)


def validate_action(
    action: Action, *, observation: Observation | None, status: BackendStatus
) -> Point | None:
    """Validate current state just before I/O; return a native pixel if needed.

    Adapters must serialize validation+dispatch per target. Observing, reconnecting,
    and geometry changes must not interleave between these two operations.
    JSON/schema validation alone cannot establish any of these preconditions.
    """
    if action.target_id != status.target_id:
        raise ContractViolation("wrong_target", "action targets another device")
    if not status.connected:
        raise ContractViolation(
            "disconnected", "backend is disconnected before dispatch"
        )
    if action.connection_generation != status.connection_generation:
        raise ContractViolation("stale_connection", "connection generation has changed")
    if (
        observation is None
        or observation.observation_id != action.observation_id
        or observation.target_id != status.target_id
        or observation.connection_generation != status.connection_generation
        or observation.geometry != status.geometry
    ):
        raise ContractViolation("stale_observation", "observe again before dispatch")
    native_point = None
    if isinstance(action.operation, (PointerMove, PointerClick)):
        try:
            native_point = observation.geometry.to_native(action.operation.point)
        except ValueError as error:
            raise ContractViolation("out_of_bounds", str(error)) from error
    if not status.capabilities.supports(action):
        raise ContractViolation("unsupported_operation", "operation is not supported")
    return native_point


class Backend(Protocol):
    """Async adapter seam; transport details and fixture state stay behind it.

    status() returns current connection/geometry/capabilities. observe() yields a
    new observation reference without asserting video liveness. Each successful
    reconnect increments generation and invalidates previous observations. Adapters
    must invalidate on every resolution/preview change, including a change back.
    After successful validation, consume the observation reference under the same
    lock before entering target I/O. Failure/cancellation must not restore it;
    a further action requires observe(). Pre-I/O rejections do not consume it.
    send() revalidates Action then checks current state before any target I/O.
    Known pre-I/O failures return rejected/not_applied; post-dispatch transport
    failures return uncertain/unknown. Timeouts never mean safe to replay.
    All acknowledgement correlation fields echo the submitted action, even when
    rejecting an old generation or another target. status() reports current state.
    """

    async def status(self) -> BackendStatus: ...

    async def observe(self) -> Observation: ...

    async def send(self, action: Action) -> Acknowledgement: ...
