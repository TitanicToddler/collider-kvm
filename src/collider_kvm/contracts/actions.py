"""Discriminated operations, dispatch envelopes, and explicit outcome uncertainty."""

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from collider_kvm.contracts.base import ContractModel, NonEmptyStr, PositiveInt
from collider_kvm.contracts.observations import Point

ActionKind = Literal[
    "key_press",
    "pointer_move",
    "pointer_click",
    "scroll",
    "release_all",
    "media_mount",
    "media_eject",
    "power",
]
PowerOperation = Literal["on", "off", "reset"]


class KeyPress(ContractModel):
    """One complete chord, including an optional bounded hold before release."""

    kind: Literal["key_press"] = "key_press"
    key: NonEmptyStr
    modifiers: tuple[NonEmptyStr, ...] = ()
    hold_seconds: float = Field(default=0.0, ge=0, lt=300)

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        if (
            len(set(self.modifiers)) != len(self.modifiers)
            or self.key in self.modifiers
        ):
            raise ValueError("chord keys must be distinct")
        return self


class PointerMove(ContractModel):
    kind: Literal["pointer_move"] = "pointer_move"
    point: Point


class PointerClick(ContractModel):
    kind: Literal["pointer_click"] = "pointer_click"
    point: Point
    button: Literal["left", "right", "middle"] = "left"


class Scroll(ContractModel):
    """Signed logical wheel detents; positive x=right, positive y=down."""

    kind: Literal["scroll"] = "scroll"
    delta_x: int = Field(default=0, ge=-100, le=100)
    delta_y: int = Field(default=0, ge=-100, le=100)

    @model_validator(mode="after")
    def nonzero(self) -> Self:
        if self.delta_x == self.delta_y == 0:
            raise ValueError("scroll must have a nonzero delta")
        return self


class ReleaseAll(ContractModel):
    kind: Literal["release_all"] = "release_all"


class MediaMount(ContractModel):
    kind: Literal["media_mount"] = "media_mount"
    media_ref: NonEmptyStr


class MediaEject(ContractModel):
    kind: Literal["media_eject"] = "media_eject"


class Power(ContractModel):
    kind: Literal["power"] = "power"
    operation: PowerOperation


Operation = Annotated[
    KeyPress
    | PointerMove
    | PointerClick
    | Scroll
    | ReleaseAll
    | MediaMount
    | MediaEject
    | Power,
    Field(discriminator="kind"),
]


class ActionProposal(ContractModel):
    """Planner input; timeout_seconds sets dispatch's cancellation deadline.

    The caller awaits adapter cancellation cleanup, so return may take longer.
    """

    operation: Operation
    timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    risk: Literal["low", "consequential"]
    expected_postcondition: NonEmptyStr | None = None

    @model_validator(mode="after")
    def consequential_operations(self) -> Self:
        if (
            isinstance(self.operation, KeyPress)
            and self.operation.hold_seconds >= self.timeout_seconds
        ):
            raise ValueError("key hold must fit inside its action timeout")
        if (
            isinstance(self.operation, (MediaMount, MediaEject, Power))
            and self.risk != "consequential"
        ):
            raise ValueError("media/power operations must be consequential")
        return self


class Action(ActionProposal):
    run_id: NonEmptyStr
    action_id: NonEmptyStr
    target_id: NonEmptyStr
    observation_id: NonEmptyStr
    connection_generation: PositiveInt


ErrorCode = Literal[
    "unsupported_operation",
    "stale_observation",
    "stale_connection",
    "wrong_target",
    "out_of_bounds",
    "disconnected",
    "timeout",
    "transport_error",
    "invalid_action",
]


class ActionError(ContractModel):
    code: ErrorCode
    message: NonEmptyStr


class Acknowledgement(ContractModel):
    """Dispatch evidence, never task success or a promise of exactly-once effects.

    run_id/action_id/target_id/connection_generation always echo the submitted
    action, including on rejection. Query Backend.status() for current state.
    """

    run_id: NonEmptyStr
    action_id: NonEmptyStr
    target_id: NonEmptyStr
    connection_generation: PositiveInt
    acknowledged_at: AwareDatetime
    status: Literal["applied", "accepted", "rejected", "uncertain"]
    application: Literal["applied", "not_applied", "unknown"]
    error: ActionError | None = None

    @model_validator(mode="after")
    def consistent_outcome(self) -> Self:
        if self.status == "applied":
            valid = self.application == "applied" and self.error is None
        elif self.status == "accepted":
            valid = self.application == "unknown" and self.error is None
        elif self.status == "rejected":
            valid = self.application == "not_applied" and self.error is not None
        else:
            valid = self.application == "unknown" and self.error is not None
        if not valid:
            raise ValueError("inconsistent acknowledgement status/application/error")
        if (
            self.error is not None
            and self.error.code in {"timeout", "transport_error"}
            and self.status != "uncertain"
        ):
            raise ValueError("transport failures cannot establish non-application")
        return self
