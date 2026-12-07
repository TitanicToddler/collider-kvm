"""Actual renderer ownership for benchmark configuration and neighboring reload."""

import asyncio
import gc
from typing import Any, Literal

import pytest
from playwright.async_api import Page

from collider_kvm.simulator import session as session_module
from collider_kvm.simulator.session import BrowserSession
from collider_kvm.simulator.tasks import open_task, task_spec
from tests.test_simulator_task_lifecycle import _request_reboot


@pytest.mark.parametrize("variant", ["dev-classic", "heldout-console"])
@pytest.mark.parametrize("failure", ["cancel", "timeout"])
def test_benchmark_startup_configure_owns_unresolved_renderer_and_collects_errors(
    monkeypatch: pytest.MonkeyPatch,
    variant: Literal["dev-classic", "heldout-console"],
    failure: str,
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        errors: list[dict[str, Any]] = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, detail: errors.append(detail))
        sessions: list[BrowserSession] = []
        original_init, original_evaluate = BrowserSession.__init__, Page.evaluate
        entered = asyncio.Event()

        def session_init(self: BrowserSession, *args: Any, **kwargs: Any) -> None:
            original_init(self, *args, **kwargs)
            sessions.append(self)

        async def evaluate(
            self: Page, expression: str, *args: Any, **kwargs: Any
        ) -> Any:
            if "fixture.configure" in expression:
                entered.set()
                return await original_evaluate(self, "() => new Promise(() => {})")
            return await original_evaluate(self, expression, *args, **kwargs)

        monkeypatch.setattr(BrowserSession, "__init__", session_init)
        monkeypatch.setattr(Page, "evaluate", evaluate)
        monkeypatch.setattr(session_module, "LIFECYCLE_TIMEOUT_SECONDS", 0.15)

        async def startup() -> None:
            async with open_task(task_spec("persist-setting", variant=variant)):
                raise AssertionError("unresolved configuration must not yield a task")

        try:
            pending = asyncio.create_task(startup())
            await asyncio.wait_for(entered.wait(), 3)
            assert sessions[0].native.pending
            if failure == "cancel":
                pending.cancel("original benchmark-startup cancellation")
                with pytest.raises(
                    asyncio.CancelledError, match="original benchmark-startup"
                ):
                    await asyncio.wait_for(pending, 3)
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(pending, 3)
            session = sessions[0]
            assert session.closed and not session.native.pending
            assert session.browser is not None and not session.browser.is_connected()
            gc.collect()
            await asyncio.sleep(0.05)
            assert errors == [], errors
        finally:
            loop.set_exception_handler(previous)

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["dev-classic", "heldout-console"])
@pytest.mark.parametrize("renderer", ["delayed", "unresolved"])
def test_cancelled_task_reset_retains_native_work_until_late_configuration_settles(
    monkeypatch: pytest.MonkeyPatch,
    variant: Literal["dev-classic", "heldout-console"],
    renderer: str,
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        errors: list[dict[str, Any]] = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, detail: errors.append(detail))
        session: BrowserSession | None = None
        try:
            async with open_task(
                task_spec("persist-setting", variant=variant)
            ) as episode:
                session = episode._session
                original = Page.evaluate
                entered = asyncio.Event()
                new_spec = task_spec("setup-wizard", variant=variant)

                async def evaluate(
                    self: Page, expression: str, arg: Any = None, **kwargs: Any
                ) -> Any:
                    if "fixture.configure" in expression:
                        entered.set()
                        return await original(
                            self,
                            """async config => {
                            window.testConfigureEntered = true;
                            await new Promise(resolve => {
                                if (config.seed === 123456) return;
                                setTimeout(resolve, 350);
                            });
                            window.fixture.configure(config);
                            window.testConfigureCompleted = true;
                        }""",
                            {**arg, "seed": 123456}
                            if renderer == "unresolved"
                            else arg,
                        )
                    return await original(self, expression, arg, **kwargs)

                with monkeypatch.context() as patch:
                    patch.setattr(Page, "evaluate", evaluate)
                    pending = asyncio.create_task(episode.reset(new_spec))
                    await asyncio.wait_for(entered.wait(), 3)
                    await session.page.wait_for_function(
                        "() => window.testConfigureEntered === true"
                    )
                    assert session.native.pending
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    assert not session.connected and session.native.pending
                    assert not await episode.backend._input_idle()
                    with pytest.raises(ConnectionError):
                        await episode.backend.observe()
                    if renderer == "delayed":
                        assert await session.native.drain(loop.time() + 3)
                        state = await original(
                            session.page, "() => window.fixture.state()"
                        )
                        assert state["kind"] == episode.spec.kind == "setup-wizard"
                        assert episode.spec == new_spec
                        assert (
                            not session.connected
                            and await episode.backend._input_idle()
                        )
                    else:
                        assert not await session.native.drain(loop.time() + 0.02)
                        assert episode.spec.kind == "persist-setting"
            assert session is not None
            assert await session.native.drain(loop.time() + 1)
            gc.collect()
            await asyncio.sleep(0.05)
            assert errors == [], errors
        finally:
            loop.set_exception_handler(previous)

    asyncio.run(scenario())


def test_benchmark_reboot_service_owns_late_renderer_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting")) as episode:
            await _request_reboot(episode)
            session = episode._session
            original = Page.reload
            entered = asyncio.Event()

            async def reload(self: Page, *args: Any, **kwargs: Any) -> Any:
                response = await original(self, *args, **kwargs)
                entered.set()
                await self.evaluate(
                    "() => new Promise(resolve => setTimeout(resolve, 350))"
                )
                return response

            monkeypatch.setattr(Page, "reload", reload)
            pending = asyncio.create_task(episode.service_lifecycle())
            await asyncio.wait_for(entered.wait(), 3)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert session.native.pending and not await episode.backend._input_idle()
            assert not (await episode.backend.status()).connected
            assert await session.native.drain(asyncio.get_running_loop().time() + 3)
            assert not session.connected and await episode.backend._input_idle()
            assert (await episode.snapshot_state()).boots == 1

    asyncio.run(scenario())
