"""Public screenshot/HID adapter over the private local browser session."""

import asyncio
from datetime import UTC, datetime
from typing import Literal

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionError,
    BackendStatus,
    Capabilities,
    ContractViolation,
    KeyPress,
    Observation,
    Point,
    PointerClick,
    PointerMove,
    ReleaseAll,
    Scroll,
    validate_action,
)
from collider_kvm.simulator import session as session_module
from collider_kvm.simulator.session import BrowserSession

KEYS = {"ENTER": "Enter", "SPACE": "Space", "ESC": "Escape", "TAB": "Tab"}
MODIFIERS = {"SHIFT": "Shift", "CTRL": "Control", "ALT": "Alt", "META": "Meta"}
CAPABILITIES = Capabilities(
    key_codes=tuple(KEYS),
    modifier_codes=tuple(MODIFIERS),
    max_key_hold_seconds=299.0,
    pointer_move=True,
    pointer_click=True,
    scroll=True,
    release_all=True,
)


class SimulatorBackend:
    """Only status/observe/send are public; fixture controls belong to the harness."""

    def __init__(self, session: BrowserSession) -> None:
        self._session = session

    def _status(self) -> BackendStatus:
        session = self._session
        return BackendStatus(
            target_id=session.target_id,
            connection_generation=session.generation,
            connected=session.available(),
            geometry=session.geometry,
            capabilities=CAPABILITIES,
        )

    async def status(self) -> BackendStatus:
        async with self._session.lock:
            return self._status()

    async def _reconnect(self, *, refresh_auth: bool = False) -> None:
        session = self._session
        if session.recovery_requires_reset:
            raise ConnectionError("native lifecycle requires explicit reinitialization")
        if session._faults is not None and session._faults._recoverable_outage:
            await session._faults.reconnect(refresh_auth=refresh_auth)
            return
        async with session.lock:
            if session.recovery_requires_reset:
                raise ConnectionError(
                    "native lifecycle requires explicit reinitialization"
                )
            if (
                session.closed
                or session.browser is None
                or not session.browser.is_connected()
                or session.page.is_closed()
            ):
                raise ConnectionError("simulator target unavailable")
            session.observation = None
            await session.reconnect_inputs()
            session.generation += 1
            session.connected = True

    async def _recovery_guard(self, frame: Observation) -> bool:
        session = self._session
        async with session.lock:
            return (
                session.available()
                and not session.recovery_requires_reset
                and not session.native.pending
                and not session.held_keys
                and not session.held_buttons
                and session.observation == frame
                and session.generation == frame.connection_generation
                and session.geometry == frame.geometry
            )

    async def observe(self) -> Observation:
        try:
            async with asyncio.timeout(session_module.CAPTURE_TIMEOUT_SECONDS):
                await self._session.lock.acquire()
        except TimeoutError as error:
            # This caller never owned capture; preserve the current owner's ref.
            raise session_module.SimulatorInfrastructureError("capture") from error
        try:
            if not self._status().connected:
                raise ConnectionError("simulator backend is disconnected")
            # Capture owns its full deadline and bounded cancellation cleanup.
            return await self._session.capture()
        finally:
            self._session.lock.release()

    async def send(self, action: Action) -> Acknowledgement:
        action = Action.model_validate(action)
        session = self._session
        async with session.lock:
            try:
                native = validate_action(
                    action, observation=session.observation, status=self._status()
                )
            except ContractViolation as error:
                return self._reply(action, status="rejected", error=error.error)
            # A cancellation or failure after this boundary never restores the ref.
            session.observation = None
            if session.native.pending or session.held_keys or session.held_buttons:
                session.connected = False
                return self._reply(
                    action,
                    status="uncertain",
                    error=ActionError(
                        code="transport_error", message="native input requires cleanup"
                    ),
                )
            stopped = asyncio.Event()
            pending: asyncio.Task[None] | None = None
            try:
                if session._faults is not None:
                    await session._faults.phase("before_apply", action)
                pending = session.native.start(self._dispatch(action, native, stopped))
                session._input_task, session._input_stop = pending, stopped
                await asyncio.shield(pending)
                if session._faults is not None:
                    await session._faults.phase("after_apply", action)
            except asyncio.CancelledError as error:
                stopped.set()
                session.connected = False
                if pending is not None:
                    try:
                        async with asyncio.timeout(
                            session_module.CLEANUP_TIMEOUT_SECONDS
                        ):
                            await asyncio.shield(pending)
                    except BaseException as cleanup_error:
                        error.add_note(
                            f"input cleanup pending/failed: {type(cleanup_error).__name__}"
                        )
                raise
            except (PlaywrightError, OSError, EOFError, ExceptionGroup) as error:
                if session.held_keys or session.held_buttons:
                    session.connected = False
                return self._reply(
                    action,
                    status="uncertain",
                    error=ActionError(
                        code="timeout"
                        if isinstance(error, (PlaywrightTimeout, TimeoutError))
                        else "transport_error",
                        message="simulator input outcome unavailable; do not replay automatically",
                    ),
                )
            # Chromium accepted HID. This does not assert the application's effect.
            return self._reply(action, status="accepted")

    async def _input_idle(self) -> bool:
        session = self._session
        async with session.lock:
            return not (
                session.native.pending or session.held_keys or session.held_buttons
            )

    async def _dispatch(
        self, action: Action, native: Point | None, stopped: asyncio.Event
    ) -> None:
        session = self._session
        page = self._session.page
        operation = action.operation
        original: BaseException | None = None
        try:
            if isinstance(operation, KeyPress):
                chord = [MODIFIERS[key] for key in operation.modifiers] + [
                    KEYS[operation.key]
                ]
                for key in chord:
                    if stopped.is_set():
                        return
                    session.held_keys.add(
                        key
                    )  # Even a lost down ACK can leave it held.
                    await page.keyboard.down(key)
                if operation.hold_seconds:
                    try:
                        async with asyncio.timeout(operation.hold_seconds):
                            await stopped.wait()
                    except TimeoutError:
                        pass
                if session._faults is not None and session._faults.drop_release:
                    session._faults.drop_release = False
                    await session._faults.release_dropped(stopped=stopped)
                else:
                    for key in reversed(chord):
                        await page.keyboard.up(key)
                        session.held_keys.discard(key)
            elif isinstance(operation, (PointerMove, PointerClick)):
                if native is None:
                    raise RuntimeError("validated pointer action has no native point")
                await page.mouse.move(native.x + 0.5, native.y + 0.5)
                if isinstance(operation, PointerClick) and not stopped.is_set():
                    session.held_buttons.add(operation.button)
                    await page.mouse.down(button=operation.button)
                    await page.mouse.up(button=operation.button)
                    session.held_buttons.discard(operation.button)
            elif isinstance(operation, Scroll):
                if not stopped.is_set():
                    await page.mouse.wheel(
                        operation.delta_x * 100, operation.delta_y * 100
                    )
            elif isinstance(operation, ReleaseAll):
                await session.release_inputs(all_inputs=True)
            else:
                raise RuntimeError(
                    "unadvertised operation passed capability validation"
                )
        except BaseException as error:
            original = error
            if session._faults is not None and session._faults.drop_release:
                try:
                    await session._faults.release_dropped(
                        outcome="failed", stopped=stopped
                    )
                except Exception as metadata_error:
                    error.add_note(
                        f"fault metadata also failed: {type(metadata_error).__name__}"
                    )
            raise
        finally:
            try:
                await session.release_inputs()
            except Exception as error:
                if original is None:
                    raise
                original.add_note(f"input releases also failed: {type(error).__name__}")

    @staticmethod
    def _reply(
        action: Action,
        *,
        status: Literal["rejected", "uncertain", "accepted"],
        error: ActionError | None = None,
    ) -> Acknowledgement:
        return Acknowledgement.model_validate(
            {
                "run_id": action.run_id,
                "action_id": action.action_id,
                "target_id": action.target_id,
                "connection_generation": action.connection_generation,
                "acknowledged_at": datetime.now(UTC),
                "status": status,
                "application": "not_applied" if status == "rejected" else "unknown",
                "error": error,
            }
        )
