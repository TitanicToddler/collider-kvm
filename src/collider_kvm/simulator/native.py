"""Strong task/result ownership for native APIs which outlive Python cancellation."""

import asyncio
from collections.abc import Coroutine
from typing import Any, cast


class NativeOwner:
    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[object]] = set()

    def start[T](self, operation: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(operation)
        owned = cast(asyncio.Task[object], task)
        self._tasks.add(owned)

        def collected(done: asyncio.Task[object]) -> None:
            self._tasks.discard(done)
            if not done.cancelled():
                done.exception()  # Always retrieve native errors, even after caller exit.

        owned.add_done_callback(collected)
        return task

    @property
    def pending(self) -> bool:
        return any(not task.done() for task in self._tasks)

    async def drain(self, deadline: float) -> bool:
        tasks = {task for task in self._tasks if not task.done()}
        if tasks:
            _, pending = await asyncio.wait(
                tasks, timeout=max(0, deadline - asyncio.get_running_loop().time())
            )
            return not pending
        return True
