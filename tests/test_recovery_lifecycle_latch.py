"""R2: late actual page acquisition/configuration cannot clear lifecycle failure."""

import asyncio
import gc
from typing import Any, Literal

import pytest
from playwright.async_api import BrowserContext, Page

from collider_kvm.contracts import CoordinateTransform, Dimensions
from collider_kvm.simulator import open_simulator
from collider_kvm.simulator.tasks import open_task, task_spec


@pytest.mark.parametrize("variant", ["dev-classic", "heldout-console"])
@pytest.mark.parametrize(
    "failure", ["cancel", "cancel_and_configure_error", "configure_error"]
)
def test_r2_late_page_acquisition_and_configuration_keep_the_whole_lifecycle_latched(
    monkeypatch: pytest.MonkeyPatch,
    variant: Literal["dev-classic", "heldout-console"],
    failure: str,
) -> None:
    async def scenario() -> None:
        errors: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, details: errors.append(details))
        try:
            async with open_task(
                task_spec("persist-setting", variant=variant)
            ) as episode:
                session = episode._session
                new_page, evaluate = BrowserContext.new_page, Page.evaluate
                pages: list[Page] = []
                entered = asyncio.Event()
                replacement = task_spec("setup-wizard", seed=37, variant=variant)

                async def delayed_page(self: BrowserContext, **kwargs: Any) -> Page:
                    page = await new_page(self, **kwargs)
                    pages.append(page)
                    entered.set()
                    await evaluate(
                        page,
                        "() => new Promise(resolve => { window.testAcquired = true; window.testReleaseAcquisition = resolve; })",
                    )
                    return page

                async def configure(
                    self: Page, expression: str, arg: Any = None
                ) -> Any:
                    if (
                        "configure" in failure
                        and "window.fixture.configure(config)" in expression
                    ):
                        return await evaluate(
                            self,
                            "config => { window.fixture.configure(config); throw new Error('injected failure after actual configuration'); }",
                            arg,
                        )
                    return await evaluate(self, expression, arg)

                with monkeypatch.context() as patch:
                    patch.setattr(BrowserContext, "new_page", delayed_page)
                    patch.setattr(Page, "evaluate", configure)
                    reset = asyncio.create_task(episode.reset(replacement))
                    await asyncio.wait_for(entered.wait(), 3)
                    await pages[0].wait_for_function("() => window.testAcquired")
                    if failure != "configure_error":
                        reset.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await reset
                        assert (
                            session.recovery_requires_reset and session.native.pending
                        )
                    await evaluate(pages[0], "() => window.testReleaseAcquisition()")
                    if failure == "configure_error":
                        with pytest.raises(Exception, match="injected failure"):
                            await reset
                    assert await session.native.drain(loop.time() + 3)
                assert session.recovery_requires_reset and not session.available()
                for operation in (
                    episode.backend._reconnect,
                    episode.backend.observe,
                    episode.grade,
                ):
                    with pytest.raises(ConnectionError):
                        await operation()
                with pytest.raises(ConnectionError):
                    await episode.reset(replacement)
                actual = await evaluate(session.page, "() => window.fixture.state()")
                assert actual["kind"] == "setup-wizard" and actual["seed"] == 37
                if "configure" in failure:
                    assert (
                        episode.spec.kind == "persist-setting"
                        and episode.spec.seed == 0
                    )
                assert len(session.context.pages) == 1  # type: ignore[union-attr]
            async with open_task(replacement) as healthy:
                await healthy.backend._reconnect()
                assert await healthy.backend._recovery_guard(
                    await healthy.backend.observe()
                )
            gc.collect()
            await asyncio.sleep(0.01)
            assert errors == []
        finally:
            loop.set_exception_handler(previous)

    asyncio.run(scenario())


def test_r2_harness_reconnect_and_effective_availability_require_explicit_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_simulator() as target:
            frame = await target.backend.observe()
            original = target._session.page.set_viewport_size

            async def failed_resize(size: Any) -> None:
                await original(size)
                raise RuntimeError("failure after native viewport effect")

            with monkeypatch.context() as patch:
                patch.setattr(target._session.page, "set_viewport_size", failed_resize)
                with pytest.raises(RuntimeError):
                    await target.resize(
                        CoordinateTransform(
                            native=Dimensions(width=800, height=600),
                            preview=Dimensions(width=400, height=300),
                        )
                    )
            assert bool(target._session.recovery_requires_reset)
            with pytest.raises(ConnectionError, match="reinitialization"):
                await target.reconnect()
            target._session.connected = (
                True  # Independently exercise effective availability.
            )
            assert not target._session.available()
            assert not await target.backend._recovery_guard(frame)
            await target.reset(37)
            assert not target._session.recovery_requires_reset
            await target.reconnect()
            assert await target.backend._recovery_guard(await target.backend.observe())

    asyncio.run(scenario())
