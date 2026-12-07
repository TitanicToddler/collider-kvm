"""Shared v1 schema rules. JSON is the portable interchange boundary."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

NonEmptyStr = Annotated[str, Field(min_length=1)]
PositiveInt = Annotated[int, Field(gt=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]


class ContractModel(BaseModel):
    """Strict, immutable records; validate untrusted input, never model_construct it."""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        ser_json_bytes="base64",
        val_json_bytes="base64",
        allow_inf_nan=False,
    )
    schema_version: Literal["1.0"] = "1.0"
