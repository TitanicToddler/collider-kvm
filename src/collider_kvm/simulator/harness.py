"""Private lifecycle/state controls for synthetic fixture tests and evaluation."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from collider_kvm.contracts import CoordinateTransform
from collider_kvm.simulator.session import BrowserSession, default_geometry
from collider_kvm.simulator.state import SavedSimulatorState, SimulatorSettings

if TYPE_CHECKING:
    from collider_kvm.backends.simulator import SimulatorBackend


def _validate_geometry(geometry: CoordinateTransform) -> CoordinateTransform:
    geometry = CoordinateTransform.model_validate(geometry)
    for dimensions in (geometry.native, geometry.preview):
        if dimensions.width > 4096 or dimensions.height > 4096:
            raise ValueError(
                "simulator supports native/preview dimensions up to 4096 per axis"
            )
    return geometry


class SimulatorHarness:
    """Never pass this object, its DOM, or saved state to the planner.

    Only ``backend`` is the agent/executor boundary. Harness reset/reboot/storage
    are not public media/power capabilities and do not implement fault scheduling.
    """

    def __init__(self, session: BrowserSession) -> None:
        from collider_kvm.backends.simulator import SimulatorBackend

        self._session = session
        self.backend: SimulatorBackend = SimulatorBackend(session)

    async def reset(self, seed: int) -> None:
        """Restore seeded state and a fresh page's focus/navigation/hover baseline."""
        seed = SimulatorSettings(seed=seed).seed
        async with self._session.lock:
            self._session.observation = None
            self._session.generation += 1
            await self._session.replace_fixture_page(seed=seed)

    async def recover(self) -> None:
        """Explicitly settle an interrupted reset before requesting a new one."""
        async with self._session.lock:
            await self._session.recover_page()

    async def snapshot_state(self) -> SavedSimulatorState:
        async with self._session.lock:
            return await self._session.snapshot()

    async def save_state(self, path: Path | None = None) -> SavedSimulatorState:
        snapshot = await self.snapshot_state()
        if path is not None:
            path.write_text(snapshot.model_dump_json() + "\n", encoding="utf-8")
        return snapshot

    async def reboot(self) -> None:
        """Reload the target app from its browser-local persisted state."""
        async with self._session.lock:
            if (await self._session.snapshot()).boots == 2**53 - 1:
                raise ValueError("simulator reboot counter exhausted")
            self._session.observation = None
            self._session.generation += 1

            async def reload() -> None:
                await self._session.page.reload(wait_until="load")

            await self._session.lifecycle(reload())

    async def resize(self, geometry: CoordinateTransform) -> None:
        geometry = _validate_geometry(geometry)
        async with self._session.lock:
            self._session.observation = None

            async def resize() -> None:
                await self._session.page.set_viewport_size(
                    {"width": geometry.native.width, "height": geometry.native.height}
                )
                self._session.geometry = geometry

            await self._session.lifecycle(resize())

    async def disconnect(self) -> None:
        """Disconnect the logical KVM seam, keeping the synthetic target alive."""
        async with self._session.lock:
            self._session.connected = False
            self._session.observation = None

    async def reconnect(self) -> None:
        async with self._session.lock:
            if self._session.recovery_requires_reset:
                raise ConnectionError(
                    "native lifecycle requires explicit reinitialization"
                )
            self._session.observation = None
            if self._session.page.is_closed():
                raise ConnectionError("simulator page is closed")
            await self._session.reconnect_inputs()
            self._session.generation += 1
            self._session.connected = True


@asynccontextmanager
async def open_simulator(
    *,
    seed: int = 0,
    geometry: CoordinateTransform | None = None,
    saved_state: SavedSimulatorState | None = None,
) -> AsyncIterator[SimulatorHarness]:
    """Explicit browser lifecycle; browser binaries must be provisioned first.

    The fixture is bundled package data, served by interception with browser
    network offline. Playwright uses subprocess/CDP pipes; no local IP server.
    """
    geometry = _validate_geometry(geometry or default_geometry())
    seed = SimulatorSettings(seed=seed).seed
    if saved_state is not None:
        saved_state = SavedSimulatorState.model_validate(saved_state)
    session = BrowserSession(geometry)
    await session.start(seed=seed, saved_state=saved_state)
    try:
        yield SimulatorHarness(session)
    finally:
        await session.close()
