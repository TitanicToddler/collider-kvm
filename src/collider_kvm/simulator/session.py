"""Private browser session and fixture controls; never a planner tool surface."""

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime
from importlib.resources import files
from io import BytesIO
from secrets import randbelow
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from PIL import Image
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Route,
    WebSocketRoute,
    async_playwright,
)

from collider_kvm.contracts import (
    CaptureMetadata,
    CoordinateTransform,
    Dimensions,
    Observation,
)
from collider_kvm.control import TargetLedger
from collider_kvm.simulator.native import NativeOwner
from collider_kvm.simulator.state import SavedSimulatorState, SimulatorSettings

if TYPE_CHECKING:
    from collider_kvm.simulator.faults import FaultEngine

STARTUP_TIMEOUT_SECONDS = 30.0
CAPTURE_TIMEOUT_SECONDS = 5.0
CLEANUP_TIMEOUT_SECONDS = 5.0
LIFECYCLE_TIMEOUT_SECONDS = 5.0


class SimulatorInfrastructureError(RuntimeError):
    """Startup/capture failed; private causes are retained, never task verdicts."""

    def __init__(self, stage: Literal["startup", "capture"]) -> None:
        self.stage = stage
        super().__init__(f"simulator {stage} unavailable")


FIXTURE_URL = "http://collider-simulator.invalid/"
CHROMIUM_VERSION = (
    "149.0.7827.55"  # Playwright 1.61.0, chromium-headless-shell revision 1228.
)
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'none'; img-src 'none'; frame-src 'none'; object-src 'none'; "
    "form-action 'none'; base-uri 'none'; worker-src 'none'"
)


class BrowserSession:
    """Own one ephemeral browser/context. No local web server or IP IPC is used."""

    def __init__(
        self,
        geometry: CoordinateTransform,
        *,
        fixture_asset: Literal["fixture.html", "tasks.html"] = "fixture.html",
    ) -> None:
        if fixture_asset not in {"fixture.html", "tasks.html"}:
            raise ValueError("unsupported bundled simulator fixture")
        self._fixture_asset = fixture_asset
        self.lock = asyncio.Lock()
        self.geometry = geometry
        self.generation = 1
        self.connected = True
        self.closed = False
        self.recovery_requires_reset = False
        self.observation: Observation | None = None
        self.session_id = uuid4().hex
        self.target_id = f"simulator:{self.session_id}"
        TargetLedger(self.target_id, _fresh_synthetic=True)
        self.native = NativeOwner()
        self.held_keys: set[str] = set()
        self.held_buttons: set[Literal["left", "right", "middle"]] = set()
        self._replacement: asyncio.Task[None] | None = None
        self._input_task: asyncio.Task[None] | None = None
        self._input_stop: asyncio.Event | None = None
        self.sequence = 0
        self.challenge = randbelow(0xFFFFFF)
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self._page: Page | None = None
        self.blocked_requests: list[str] = []
        self._faults: FaultEngine | None = None
        self._last_native_png: bytes | None = None
        self._next_native_png: bytes | None = None

    def available(self) -> bool:
        """Effective availability, called under the target lock by consumers."""
        if self.recovery_requires_reset:
            self.connected = False
            self.observation = None
        if not self.connected:
            return False
        if (
            self.closed
            or self.browser is None
            or not self.browser.is_connected()
            or self._page is None
            or self._page.is_closed()
        ):
            self.connected = False
            self.observation = None
            return False
        return True

    @property
    def page(self) -> Page:
        if self._page is None or self.closed:
            raise ConnectionError("simulator browser is not open")
        return self._page

    def _is_closed(self) -> bool:
        return self.closed

    async def start(
        self, *, seed: int, saved_state: SavedSimulatorState | None
    ) -> None:
        seed = SimulatorSettings(seed=seed).seed
        try:
            async with asyncio.timeout(STARTUP_TIMEOUT_SECONDS):
                await asyncio.shield(
                    self.native.start(self._start(seed=seed, saved_state=saved_state))
                )
        except BaseException as error:
            try:
                await self.close(
                    deadline=asyncio.get_running_loop().time() + CLEANUP_TIMEOUT_SECONDS
                )
            except Exception as cleanup_error:
                error.add_note(
                    f"startup cleanup also failed: {type(cleanup_error).__name__}"
                )
            if not isinstance(error, Exception):
                raise
            raise SimulatorInfrastructureError("startup") from error

    async def _start(
        self, *, seed: int, saved_state: SavedSimulatorState | None
    ) -> None:
        seed = SimulatorSettings(seed=seed).seed
        self.playwright = await async_playwright().start()
        if self._is_closed():
            await self.playwright.stop()
            raise ConnectionError("startup was interrupted")
        self.browser = await self.playwright.chromium.launch(
            headless=True,
            chromium_sandbox=True,
            args=[
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-sync",
                "--no-first-run",
                "--host-resolver-rules=MAP * ~NOTFOUND",
                "--proxy-server=http://127.0.0.1:9",
                "--proxy-bypass-list=<-loopback>",
            ],
        )
        if self._is_closed():
            await self.browser.close()
            await self.playwright.stop()
            raise ConnectionError("startup was interrupted")
        if self.browser.version != CHROMIUM_VERSION:
            raise RuntimeError(
                "simulator requires the Playwright-pinned Chromium build"
            )
        self.context = await self.browser.new_context(
            viewport={
                "width": self.geometry.native.width,
                "height": self.geometry.native.height,
            },
            device_scale_factor=1,
            offline=True,
            service_workers="block",
            accept_downloads=False,
            locale="en-US",
            timezone_id="UTC",
            color_scheme="light",
            reduced_motion="reduce",
        )
        if self._is_closed():
            await self.context.close()
            raise ConnectionError("startup was interrupted")
        await self.context.route("**/*", self._route)
        await self.context.route_web_socket("**/*", self._block_websocket)
        await self._replace_fixture_page(
            seed=seed, saved_state=saved_state, cleanup_on_error=False
        )

    async def replace_fixture_page(
        self,
        *,
        seed: int,
        saved_state: SavedSimulatorState | None = None,
        cleanup_on_error: bool = True,
    ) -> None:
        if self.native.pending:
            raise ConnectionError(
                "native work remains owned; reset requires settlement"
            )
        stopped = asyncio.Event()
        self._replacement = self.native.start(
            self._replace_fixture_page(
                seed=seed,
                saved_state=saved_state,
                cleanup_on_error=cleanup_on_error,
                stopped=stopped,
            )
        )
        try:
            await asyncio.shield(self._replacement)
        except BaseException:
            stopped.set()
            self.connected = False
            self.observation = None
            self.recovery_requires_reset = True
            # The worker owns late new_page results and closes them. A later reset
            # is an explicit recovery and cannot overlap that work.
            raise
        else:
            # Only the successful explicit whole replacement clears this latch.
            # A retained sub-operation must never clear a newer lifecycle failure.
            self.recovery_requires_reset = False

    async def _replace_fixture_page(
        self,
        *,
        seed: int,
        saved_state: SavedSimulatorState | None = None,
        cleanup_on_error: bool = True,
        stopped: asyncio.Event | None = None,
    ) -> None:
        """Establish the same transient UI baseline for startup and seeded reset.

        A new page discards focus and the sequential keyboard-navigation position.
        Move its pointer outside the viewport before loading the fixture so neither
        hover nor a synthetic pointer-history entry survives from an earlier page.
        The caller serializes this operation and invalidates previous observations.
        Startup delegates failed-page cleanup to its bounded session teardown.
        """
        if self.context is None or self.closed:
            raise ConnectionError("simulator browser is not open")
        previous, self._page = self._page, None
        page: Page | None = None
        try:
            if previous is not None:
                await previous.close()
            page = await self.context.new_page()
            if self.closed or (stopped is not None and stopped.is_set()):
                await page.close()
                raise ConnectionError("replacement was interrupted")
            page.set_default_timeout(5_000)
            # A replacement page otherwise inherits the context's startup size,
            # which may differ from the geometry selected by a later resize.
            await page.set_viewport_size(
                {
                    "width": self.geometry.native.width,
                    "height": self.geometry.native.height,
                }
            )
            await page.mouse.move(-1, -1)
            await page.goto(FIXTURE_URL, wait_until="load")
            if saved_state is None:
                await page.evaluate("seed => window.fixture.reset(seed)", seed)
            else:
                state = SavedSimulatorState.model_validate(saved_state)
                await page.evaluate(
                    "state => window.fixture.restore(state)", state.model_dump()
                )
            if self.closed or (stopped is not None and stopped.is_set()):
                raise ConnectionError("replacement was interrupted")
        except BaseException as error:
            self.connected = False
            if page is not None and cleanup_on_error:
                try:
                    async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                        await asyncio.shield(self.native.start(page.close()))
                except Exception as cleanup_error:
                    error.add_note(
                        f"replacement page cleanup also failed: {type(cleanup_error).__name__}"
                    )
            raise
        self._page = page

    async def release_inputs(self, *, all_inputs: bool = False) -> None:
        """Best effort every release; keep uncertain entries until an up ACK."""
        keys = set(self.held_keys)
        buttons = set(self.held_buttons)
        if all_inputs:
            keys.update(
                ("Enter", "Space", "Escape", "Tab", "Shift", "Control", "Alt", "Meta")
            )
            buttons.update(("left", "right", "middle"))
            self.held_keys.update(keys)
            self.held_buttons.update(buttons)
        page = self._page
        if page is None:
            if keys or buttons:
                raise ConnectionError("input page unavailable for release")
            return
        failures: list[Exception] = []
        for key in sorted(keys):
            try:
                await page.keyboard.up(key)
                self.held_keys.discard(key)
            except Exception as error:
                failures.append(error)
        for button in sorted(buttons):
            try:
                await page.mouse.up(button=button)
                self.held_buttons.discard(button)
            except Exception as error:
                failures.append(error)
        if failures:
            raise ExceptionGroup("input releases failed", failures)

    async def reconnect_inputs(self) -> None:
        self.connected = False
        if self.native.pending:
            raise ConnectionError("native commands remain unresolved")
        await asyncio.shield(self.native.start(self.release_inputs(all_inputs=True)))

    async def lifecycle[T](self, operation: Coroutine[Any, Any, T]) -> T:
        """Bound the caller's wait while retaining all native work/results."""
        if self.native.pending:
            operation.close()
            raise ConnectionError("native work remains owned")
        try:
            async with asyncio.timeout(LIFECYCLE_TIMEOUT_SECONDS):
                return await asyncio.shield(self.native.start(operation))
        except BaseException:
            self.connected = False
            self.observation = None
            self.recovery_requires_reset = True
            raise

    async def recover_page(self) -> None:
        """Private explicit cleanup after interrupted creation/initialization.

        Closing pages terminates outstanding renderer calls. An unresolved page
        creation still owns its late result and prevents another reset meanwhile.
        This does not resolve a runtime's persistent input marker.
        """
        self.connected = False
        self.observation = None
        if self.context is None or self.closed:
            raise ConnectionError("simulator context unavailable")
        deadline = asyncio.get_running_loop().time() + CLEANUP_TIMEOUT_SECONDS
        for page in self.context.pages:
            async with asyncio.timeout_at(deadline):
                await asyncio.shield(self.native.start(page.close()))
        if not await self.native.drain(deadline):
            raise ConnectionError("native work has not settled")
        self._page = None

    async def _route(self, route: Route) -> None:
        request = route.request
        if (
            request.url == FIXTURE_URL
            and request.method == "GET"
            and request.is_navigation_request()
            and request.frame.parent_frame is None
        ):
            await route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                headers={"Content-Security-Policy": CSP, "Cache-Control": "no-store"},
                body=files("collider_kvm.simulator")
                .joinpath(self._fixture_asset)
                .read_text(),
            )
        else:
            self.blocked_requests.append(request.url)
            await route.abort("blockedbyclient")

    async def _block_websocket(self, route: WebSocketRoute) -> None:
        self.blocked_requests.append(route.url)
        await route.close(code=1008, reason="simulator has no network services")

    async def snapshot(self) -> SavedSimulatorState:
        return SavedSimulatorState.model_validate(
            await self.page.evaluate("() => window.fixture.state()")
        )

    async def capture(self) -> Observation:
        if self.native.pending:
            raise SimulatorInfrastructureError("capture")
        self.observation = None
        try:
            async with asyncio.timeout(CAPTURE_TIMEOUT_SECONDS):
                if self._faults is not None:
                    await self._faults.phase("before_observe")
                # Own this read until completion. Cancelling Playwright's API
                # coroutine directly can strand its internal response future.
                pending = self.native.start(self._capture_frame())
                try:
                    return await asyncio.shield(pending)
                except asyncio.CancelledError as interrupted:
                    self.connected = False
                    try:
                        async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                            await asyncio.shield(self.native.start(self.page.close()))
                            try:
                                await asyncio.shield(pending)
                            except Exception as native_error:
                                interrupted.add_note(
                                    f"interrupted capture ended: {type(native_error).__name__}"
                                )
                    except Exception as cleanup_error:
                        interrupted.add_note(
                            f"capture cleanup failed: {type(cleanup_error).__name__}"
                        )
                    raise
        except asyncio.CancelledError:
            self.observation = None
            raise
        except Exception as error:
            self.observation = None
            # A local liveness mismatch need not mean the transport died.
            if isinstance(error, (TimeoutError, OSError)) or not self.available():
                self.connected = False
            raise SimulatorInfrastructureError("capture") from error

    async def _capture_frame(self) -> Observation:
        """Verify a newly painted native challenge pixel before emitting a frame.

        This is evidence of this synthetic renderer's JS/compositor response only.
        It establishes no physical capture/video/device guarantee.
        """
        self.observation = None
        self.sequence += 1
        # No reuse within a session: reject exhaustion rather than wrapping.
        if self.sequence >= 0xFFFFFF:
            raise RuntimeError(
                "simulator render challenge exhausted; create a new session"
            )
        challenge = (self.challenge + self.sequence - 1) % 0xFFFFFF + 1
        echoed: int = await self.page.evaluate(
            "nonce => window.fixture.repaint(nonce)", challenge
        )
        if echoed != challenge:
            raise RuntimeError("simulator render challenge was not acknowledged")
        if self._next_native_png is None:
            raw_png = await self._capture_native()
        else:
            raw_png, self._next_native_png = self._next_native_png, None
        captured_at = datetime.now(UTC)
        with Image.open(BytesIO(raw_png)) as image:
            image.load()
            if image.size != (self.geometry.native.width, self.geometry.native.height):
                raise RuntimeError(
                    "simulator screenshot dimensions disagree with native geometry"
                )
            rgb = image.convert("RGB")
            expected = (challenge >> 16, (challenge >> 8) & 255, challenge & 255)
            if rgb.getpixel((0, 0)) != expected:
                raise RuntimeError("simulator screenshot failed its render challenge")
            self._last_native_png = raw_png
            preview = rgb.resize(
                (self.geometry.preview.width, self.geometry.preview.height),
                resample=Image.Resampling.LANCZOS,
            )
            encoded = BytesIO()
            preview.save(encoded, format="PNG")
        observation_id = f"simulator:{self.session_id}:{self.sequence}"
        self.observation = Observation(
            observation_id=observation_id,
            target_id=self.target_id,
            connection_generation=self.generation,
            received_at=datetime.now(UTC),
            capture=CaptureMetadata(
                provenance="adapter",
                captured_at=captured_at,
                clock="host",
                source_frame_id=f"simulator:{self.session_id}:render-{challenge}",
                liveness="verified",
                liveness_evidence=(
                    "simulator-only: two animation frames after challenge paint; "
                    "decoded native screenshot pixel matched the new challenge; "
                    "not physical device/video evidence"
                ),
            ),
            geometry=self.geometry,
            image_ref=f"memory:{observation_id}",
            image_png=encoded.getvalue(),
        )
        return self.observation

    async def _capture_native(self) -> bytes:
        return await self.page.screenshot(
            type="png", full_page=False, animations="disabled"
        )

    async def close(self, *, deadline: float | None = None) -> None:
        self.connected = False
        self.observation = None
        self.closed = True
        if self._input_stop is not None:
            self._input_stop.set()
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + CLEANUP_TIMEOUT_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                await asyncio.shield(self.native.start(self._shutdown(deadline)))
        finally:
            await self.native.drain(deadline)

    async def _shutdown(self, deadline: float) -> None:
        try:
            if self._input_task is not None and not self._input_task.done():
                try:
                    async with asyncio.timeout_at(
                        min(
                            deadline,
                            asyncio.get_running_loop().time()
                            + CLEANUP_TIMEOUT_SECONDS / 2,
                        )
                    ):
                        await asyncio.shield(self._input_task)
                except Exception:
                    pass
            if self._page is not None and (
                self._input_task is None or self._input_task.done()
            ):
                # Release before closing the native channel when possible.
                try:
                    async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS / 2):
                        await asyncio.shield(self.native.start(self.release_inputs()))
                except Exception:
                    pass
            if self.browser is not None:
                async with asyncio.timeout_at(deadline):
                    await asyncio.shield(self.native.start(self.browser.close()))
        finally:
            if self.playwright is not None:
                async with asyncio.timeout_at(deadline):
                    await asyncio.shield(self.native.start(self.playwright.stop()))


def default_geometry() -> CoordinateTransform:
    return CoordinateTransform(
        native=Dimensions(width=640, height=480),
        preview=Dimensions(width=320, height=240),
    )
