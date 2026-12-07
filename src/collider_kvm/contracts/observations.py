"""Public image observations and device-independent pixel geometry."""

from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from collider_kvm.contracts.base import (
    ContractModel,
    NonEmptyStr,
    NonNegativeInt,
    PositiveInt,
)


class Dimensions(ContractModel):
    width: PositiveInt
    height: PositiveInt


class Point(ContractModel):
    """Integer pixel index, zero based; right/bottom boundaries are excluded."""

    space: Literal["native", "preview"]
    x: NonNegativeInt
    y: NonNegativeInt


class CoordinateTransform(ContractModel):
    """Full-frame resize only: no crop, rotation, padding, or transport offsets."""

    kind: Literal["full_frame_resize"] = "full_frame_resize"
    native: Dimensions
    preview: Dimensions

    def to_native(self, point: Point) -> Point:
        """Map the preview pixel center to its containing native pixel.

        floor((p + 0.5) * native_size / preview_size), exactly in integers.
        Upsampling can map multiple preview pixels to the same native pixel.
        """
        dimensions = self.native if point.space == "native" else self.preview
        if point.x >= dimensions.width or point.y >= dimensions.height:
            raise ValueError("point is outside its coordinate space")
        if point.space == "native":
            return point
        return Point(
            space="native",
            x=((2 * point.x + 1) * self.native.width) // (2 * self.preview.width),
            y=((2 * point.y + 1) * self.native.height) // (2 * self.preview.height),
        )


class CaptureMetadata(ContractModel):
    """Device timestamps may use a different clock from host receipt time."""

    provenance: Literal["mock", "device", "adapter", "cache", "unknown"]
    captured_at: AwareDatetime | None = None
    clock: Literal["host", "device", "unknown"] = "unknown"
    source_frame_id: NonEmptyStr | None = None
    liveness: Literal["unknown", "verified", "stale"] = "unknown"
    liveness_evidence: NonEmptyStr | None = None

    @model_validator(mode="after")
    def evidence_required(self) -> Self:
        if self.liveness != "unknown" and self.liveness_evidence is None:
            raise ValueError("verified/stale liveness requires independent evidence")
        if self.captured_at is None and self.clock != "unknown":
            raise ValueError("clock requires a capture timestamp")
        return self


class Observation(ContractModel):
    observation_id: NonEmptyStr
    target_id: NonEmptyStr
    connection_generation: PositiveInt
    received_at: AwareDatetime
    capture: CaptureMetadata
    geometry: CoordinateTransform
    image_ref: NonEmptyStr
    image_png: bytes = Field(min_length=1, repr=False)

    @model_validator(mode="after")
    def comparable_times(self) -> Self:
        if (
            self.capture.clock == "host"
            and self.capture.captured_at is not None
            and self.capture.captured_at > self.received_at
        ):
            raise ValueError("host capture time cannot follow receipt time")
        return self
