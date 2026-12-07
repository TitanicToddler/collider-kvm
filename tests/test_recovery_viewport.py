"""Real delayed renderer mutations remain owned and fail closed on cancellation."""

import asyncio
from typing import Any

import pytest

from collider_kvm.contracts import CoordinateTransform, Dimensions
from collider_kvm.simulator.faults import (
    FaultEvent,
    FaultSchedule,
    open_fault_simulator,
)
from collider_kvm.simulator.tasks import open_task, task_spec


def test_cancelled_native_viewport_fault_keeps_ownership_and_commits_matching_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        geometry = CoordinateTransform(
            native=Dimensions(width=800, height=600),
            preview=Dimensions(width=400, height=300),
        )
        schedule = FaultSchedule(
            seed=0,
            events=(
                FaultEvent(
                    event_id="resize",
                    kind="resolution",
                    phase="before_observe",
                    occurrence=2,
                    geometry=geometry,
                ),
            ),
        )
        async with open_fault_simulator(schedule) as target:
            old = await target.backend.observe()
            page = target._session.page
            entered, finished = asyncio.Event(), asyncio.Event()
            original = page.set_viewport_size

            async def tracked(size: Any) -> None:
                entered.set()
                try:
                    await original(size)
                finally:
                    finished.set()

            monkeypatch.setattr(page, "set_viewport_size", tracked)
            busy = asyncio.create_task(
                page.evaluate(
                    "() => { const until = performance.now() + 1800; while (performance.now() < until) {} }"
                )
            )
            await asyncio.sleep(0.02)
            capture = asyncio.create_task(target.backend.observe())
            await asyncio.wait_for(entered.wait(), 2)
            assert target._session.native.pending and not finished.is_set()
            capture.cancel()
            with pytest.raises(asyncio.CancelledError):
                await capture
            assert target._session.native.pending
            assert not await target.backend._input_idle()
            assert not await target.backend._recovery_guard(old)
            with pytest.raises(ConnectionError):
                await target.backend._reconnect()
            await busy
            assert await target._session.native.drain(
                asyncio.get_running_loop().time() + 3
            )
            assert target._session.geometry == geometry
            assert page.viewport_size == {"width": 800, "height": 600}
            assert not target._session.connected
            await target.backend._reconnect()
            current = await target.backend.observe()
            assert (
                current.geometry == geometry
                and await target.backend._recovery_guard(current)
            )

    asyncio.run(scenario())


def test_transport_recovery_cannot_revive_a_cancelled_benchmark_lifecycle() -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting")) as episode:
            entered = asyncio.Event()

            async def delayed() -> None:
                entered.set()
                await episode._session.page.evaluate(
                    "() => new Promise(resolve => setTimeout(resolve, 200))"
                )

            task = asyncio.create_task(episode._session.lifecycle(delayed()))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await episode._session.native.drain(
                asyncio.get_running_loop().time() + 3
            )
            with pytest.raises(ConnectionError, match="explicit reinitialization"):
                await episode.backend._reconnect()
            assert not (await episode.backend.status()).connected
            with pytest.raises(ConnectionError, match="disconnected"):
                await episode.reset(episode.spec)
        async with open_task(task_spec("persist-setting")) as replacement:
            await replacement.backend._reconnect()
            frame = await replacement.backend.observe()
            assert await replacement.backend._recovery_guard(frame)

    asyncio.run(scenario())
