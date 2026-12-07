"""Tiny stateful mock, not the interactive simulator planned in PRO-318."""

import asyncio
import struct
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionError,
    BackendStatus,
    Capabilities,
    CaptureMetadata,
    ContractViolation,
    CoordinateTransform,
    Dimensions,
    KeyPress,
    Observation,
    validate_action,
)
from collider_kvm.control import TargetLedger


def _solid_png(dimensions: Dimensions, *, confirmed: bool) -> bytes:
    """Render the same tiny fixture at a requested preview size for resize tests."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    pixel = b"\x00\xff\x00" if confirmed else b"\x00\x00\x00"
    scanline = b"\x00" + pixel * dimensions.width
    header = struct.pack(">IIBBBBB", dimensions.width, dimensions.height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(scanline * dimensions.height))
        + chunk(b"IEND", b"")
    )


@dataclass
class MockTarget:
    """Fixture state owned by the backend and independently read by evaluation."""

    confirmed: bool = False
    received_keys: list[str] = field(default_factory=list)
    _incarnation: str = field(default_factory=lambda: f"mock:{uuid4().hex}", init=False)

    @property
    def target_id(self) -> str:
        return self._incarnation

    def press(self, key: str) -> None:
        """ENTER confirms; ESC leaves the target unchanged."""
        if key not in {"ENTER", "ESC"}:
            raise ValueError(f"Unsupported mock key: {key!r}")
        self.received_keys.append(key)
        if key == "ENTER":
            self.confirmed = True


class MockBackend:
    """Image/input seam with serialized state validation and typed rejections.

    resize(), disconnect(), reconnect() are harness controls, not agent tools.
    No fixture state is included in observations or status records.
    """

    def __init__(self, target: MockTarget, *, target_id: str | None = None) -> None:
        self._target = target
        self._target_id = target.target_id if target_id is None else target_id
        TargetLedger(self._target_id, _fresh_synthetic=target_id is None)
        self._generation = 1
        self._connected = True
        self._geometry = CoordinateTransform(
            native=Dimensions(width=1, height=1), preview=Dimensions(width=1, height=1)
        )
        self._capabilities = Capabilities(key_codes=("ENTER", "ESC"), release_all=True)
        self._observation: Observation | None = None
        self._session_id = uuid4().hex
        self._sequence = 0
        self._lock = asyncio.Lock()

    def _status(self) -> BackendStatus:
        return BackendStatus(
            target_id=self._target_id,
            connection_generation=self._generation,
            connected=self._connected,
            geometry=self._geometry,
            capabilities=self._capabilities,
        )

    async def status(self) -> BackendStatus:
        async with self._lock:
            return self._status()

    async def _input_idle(self) -> bool:
        async with self._lock:
            return True  # This synchronous fixture cannot retain native input.

    async def _reconnect(self, *, refresh_auth: bool = False) -> None:
        await self.reconnect()

    async def _recovery_guard(self, frame: Observation) -> bool:
        async with self._lock:
            return (
                self._connected
                and self._observation == frame
                and frame.connection_generation == self._generation
                and frame.geometry == self._geometry
            )

    async def observe(self) -> Observation:
        async with self._lock:
            if not self._connected:
                raise ConnectionError("mock backend is disconnected")
            self._sequence += 1
            observation_id = f"{self._session_id}:{self._sequence}"
            self._observation = Observation(
                observation_id=observation_id,
                target_id=self._target_id,
                connection_generation=self._generation,
                received_at=datetime.now(UTC),
                capture=CaptureMetadata(provenance="mock"),
                geometry=self._geometry,
                image_ref=f"memory:{observation_id}",
                image_png=_solid_png(
                    self._geometry.preview, confirmed=self._target.confirmed
                ),
            )
            return self._observation

    async def send(self, action: Action) -> Acknowledgement:
        # Instances can be made unsafely with model_copy/model_construct; revalidate.
        action = Action.model_validate(action)
        async with self._lock:
            try:
                validate_action(
                    action, observation=self._observation, status=self._status()
                )
            except ContractViolation as error:
                return Acknowledgement(
                    run_id=action.run_id,
                    action_id=action.action_id,
                    target_id=action.target_id,
                    connection_generation=action.connection_generation,
                    acknowledged_at=datetime.now(UTC),
                    status="rejected",
                    application="not_applied",
                    error=error.error,
                )
            # Consume while holding the lock and before any target I/O. The
            # reference must remain consumed even if target input raises/cancels.
            self._observation = None
            operation = action.operation
            try:
                if isinstance(operation, KeyPress):
                    self._target.press(operation.key)
                # release_all has no effect: this mock never retains held input.
            except (OSError, EOFError) as error:
                return Acknowledgement(
                    run_id=action.run_id,
                    action_id=action.action_id,
                    target_id=action.target_id,
                    connection_generation=action.connection_generation,
                    acknowledged_at=datetime.now(UTC),
                    status="uncertain",
                    application="unknown",
                    error=ActionError(
                        code="timeout"
                        if isinstance(error, TimeoutError)
                        else "transport_error",
                        message="target input outcome unavailable; do not replay automatically",
                    ),
                )
            return Acknowledgement(
                run_id=action.run_id,
                action_id=action.action_id,
                target_id=action.target_id,
                connection_generation=action.connection_generation,
                acknowledged_at=datetime.now(UTC),
                status="applied",
                application="applied",
            )

    async def resize(self, geometry: CoordinateTransform) -> None:
        """Harness-only geometry transition; invalidate even a change back."""
        geometry = CoordinateTransform.model_validate(geometry)
        async with self._lock:
            self._geometry = geometry
            self._observation = None

    async def disconnect(self) -> None:
        async with self._lock:
            self._connected = False
            self._observation = None

    async def reconnect(self) -> None:
        async with self._lock:
            self._generation += 1
            self._connected = True
            self._observation = None
