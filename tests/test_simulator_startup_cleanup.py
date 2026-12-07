"""Cooperative cleanup bounds and original failure evidence, without rollback claims."""

import asyncio
from types import SimpleNamespace
from typing import Literal, cast

import pytest
from playwright.async_api import BrowserContext, Page

from collider_kvm.simulator import session as session_module
from collider_kvm.simulator.session import (
    BrowserSession,
    SimulatorInfrastructureError,
    default_geometry,
)


class StartupProbe:
    def __init__(
        self, *, setup_fails: bool, cleanup_fails: bool, stop_hangs: bool = False
    ) -> None:
        self.setup_fails = setup_fails
        self.cleanup_fails = cleanup_fails
        self.stop_hangs = stop_hangs
        self.setup_error = OSError("original fixture setup failure")
        self.setup_entered = asyncio.Event()
        self.page_close_entered = asyncio.Event()
        self.session_close_entered = asyncio.Event()
        self.driver_stop_entered = asyncio.Event()
        self.never = asyncio.Event()
        self.page = SimpleNamespace(
            mouse=SimpleNamespace(move=self.noop),
            set_default_timeout=lambda _: None,
            set_viewport_size=self.noop,
            goto=self.setup,
            close=self.page_close,
        )
        self.context = SimpleNamespace(
            route=self.noop, route_web_socket=self.noop, new_page=self.new_page
        )

    async def noop(self, *args: object, **kwargs: object) -> None:
        pass

    async def setup(self, *args: object, **kwargs: object) -> None:
        self.setup_entered.set()
        if self.setup_fails:
            raise self.setup_error
        await self.never.wait()

    async def page_close(self) -> None:
        self.page_close_entered.set()
        await self.never.wait()

    async def session_close(self) -> None:
        self.session_close_entered.set()
        if self.cleanup_fails:
            raise OSError("secondary session cleanup failure")
        await self.never.wait()

    async def stop(self) -> None:
        self.driver_stop_entered.set()
        if self.stop_hangs:
            await self.never.wait()

    async def new_page(self) -> SimpleNamespace:
        return self.page

    async def new_context(self, **kwargs: object) -> SimpleNamespace:
        return self.context

    async def launch(self, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            version=session_module.CHROMIUM_VERSION,
            new_context=self.new_context,
            close=self.session_close,
        )

    async def start(self) -> SimpleNamespace:
        return SimpleNamespace(
            chromium=SimpleNamespace(launch=self.launch), stop=self.stop
        )

    def driver(self) -> SimpleNamespace:
        return SimpleNamespace(start=self.start)


@pytest.mark.parametrize("failure", ["deadline", "setup_error", "caller_cancel"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_startup_cleanup_is_bounded_and_preserves_original_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure: Literal["deadline", "setup_error", "caller_cancel"],
    cleanup_fails: bool,
) -> None:
    async def scenario() -> None:
        probe = StartupProbe(
            setup_fails=failure == "setup_error", cleanup_fails=cleanup_fails
        )
        monkeypatch.setattr(session_module, "async_playwright", probe.driver)
        monkeypatch.setattr(session_module, "STARTUP_TIMEOUT_SECONDS", 0.03)
        monkeypatch.setattr(session_module, "CLEANUP_TIMEOUT_SECONDS", 0.04)
        session = BrowserSession(default_geometry())
        pending = asyncio.create_task(session.start(seed=0, saved_state=None))
        if failure == "caller_cancel":
            await asyncio.wait_for(probe.setup_entered.wait(), timeout=1)
            pending.cancel("original caller cancellation")
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await asyncio.wait_for(pending, timeout=1)
            original: BaseException = cancelled.value
            assert str(original) == "original caller cancellation"
        else:
            with pytest.raises(SimulatorInfrastructureError) as infrastructure:
                await asyncio.wait_for(pending, timeout=1)
            assert infrastructure.value.stage == "startup"
            cause = infrastructure.value.__cause__
            assert cause is not None
            if failure == "setup_error":
                assert cause is probe.setup_error
                original = cause
            else:
                assert isinstance(cause, TimeoutError)
                assert isinstance(cause.__cause__, asyncio.CancelledError)
                original = cause
        assert probe.setup_entered.is_set()
        assert not probe.page_close_entered.is_set()
        assert (
            probe.session_close_entered.is_set() and probe.driver_stop_entered.is_set()
        )
        assert session.closed and not session.connected
        expected = "OSError" if cleanup_fails else "TimeoutError"
        assert f"startup cleanup also failed: {expected}" in original.__notes__

    asyncio.run(scenario())


def test_startup_browser_and_driver_teardown_share_one_cleanup_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        probe = StartupProbe(setup_fails=True, cleanup_fails=False, stop_hangs=True)
        monkeypatch.setattr(session_module, "async_playwright", probe.driver)
        monkeypatch.setattr(session_module, "STARTUP_TIMEOUT_SECONDS", 0.03)
        monkeypatch.setattr(session_module, "CLEANUP_TIMEOUT_SECONDS", 0.04)
        session = BrowserSession(default_geometry())
        with pytest.raises(SimulatorInfrastructureError) as failure:
            await asyncio.wait_for(session.start(seed=0, saved_state=None), timeout=1)
        assert failure.value.__cause__ is probe.setup_error
        assert (
            probe.session_close_entered.is_set() and probe.driver_stop_entered.is_set()
        )
        assert (
            "startup cleanup also failed: TimeoutError" in probe.setup_error.__notes__
        )
        assert session.closed and not session.connected

    asyncio.run(scenario())


def test_replacement_page_cleanup_timeout_retains_setup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        probe = StartupProbe(setup_fails=True, cleanup_fails=False)
        session = BrowserSession(default_geometry())
        session.context = cast(BrowserContext, probe.context)
        monkeypatch.setattr(session_module, "CLEANUP_TIMEOUT_SECONDS", 0.03)
        with pytest.raises(OSError) as failure:
            await asyncio.wait_for(session.replace_fixture_page(seed=0), timeout=1)
        assert failure.value is probe.setup_error
        assert probe.page_close_entered.is_set() and not session.connected
        assert "replacement page cleanup also failed: TimeoutError" in (
            failure.value.__notes__
        )

    asyncio.run(scenario())


def test_native_startup_timeout_delegates_never_resolving_page_close_to_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        original_goto = Page.goto
        setup_entered, close_entered, never = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )

        async def stalled_setup(self: Page, *args: object, **kwargs: object) -> None:
            await original_goto(self, session_module.FIXTURE_URL, wait_until="load")
            setup_entered.set()
            await never.wait()

        async def stalled_close(self: Page, *args: object, **kwargs: object) -> None:
            close_entered.set()
            await never.wait()

        session = BrowserSession(default_geometry())
        with monkeypatch.context() as patch:
            patch.setattr(session_module, "STARTUP_TIMEOUT_SECONDS", 3.0)
            patch.setattr(session_module, "CLEANUP_TIMEOUT_SECONDS", 1.0)
            patch.setattr(Page, "goto", stalled_setup)
            patch.setattr(Page, "close", stalled_close)
            try:
                with pytest.raises(SimulatorInfrastructureError) as failure:
                    await asyncio.wait_for(session.start(seed=0, saved_state=None), 5)
                assert failure.value.stage == "startup"
                assert isinstance(failure.value.__cause__, TimeoutError)
                assert setup_entered.is_set() and not close_entered.is_set()
                assert session.closed and not session.connected
                assert (
                    session.browser is not None and not session.browser.is_connected()
                )
            finally:
                await session.close()

    asyncio.run(scenario())
