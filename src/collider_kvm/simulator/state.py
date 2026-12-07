"""Private simulator snapshot records, never planner input or success oracles."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Seed = Annotated[int, Field(ge=0, le=0xFFFFFFFF)]


class PointerState(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, revalidate_instances="always"
    )
    x: int = Field(ge=0, le=2**53 - 1)
    y: int = Field(ge=0, le=2**53 - 1)


class SavedSimulatorState(BaseModel):
    """Versioned fixture storage, independent of the public backend schema."""

    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, revalidate_instances="always"
    )
    version: Literal[1] = 1
    seed: Seed
    enabled: bool
    counter: int = Field(ge=0, le=2**53 - 1)
    boots: int = Field(ge=0, le=2**53 - 1)
    last_pointer: PointerState | None = None
    last_key: Literal["ENTER", "SPACE", "ESC", "TAB"] | None = None


class SimulatorSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    seed: Seed = 0
