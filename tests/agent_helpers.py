"""Offline fixtures for job authority, resource and frontend tests."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from collider_kvm.agent.fake import ScriptedProvider
from collider_kvm.agent.planning import (
    Decision,
    ProgressContext,
    ProviderReply,
    VisionProvider,
)
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import ActionProposal, AgentTask, KeyPress, Observation
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.job import Command, JobService
from tests.journal_helpers import journal_task
from tests.runtime_helpers import fixture_operator


def decision(*, risk: Literal["low", "consequential"] = "low") -> Decision:
    return Decision(
        kind="action",
        proposal=ActionProposal(operation=KeyPress(key="ENTER"), risk=risk),
        reason="offline public task",
    )


class WaitingProvider(ScriptedProvider):
    def __init__(self, *, charged: bool = False, timeout: float = 1.0) -> None:
        super().__init__((decision(),))
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.calls = 0
        self.timeout_seconds = timeout
        self.bound = (
            Resources(model_calls=1, model_tokens=10, cost_microusd=5)
            if charged
            else Resources()
        )

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply:
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return ProviderReply(text=decision().model_dump_json(), usage=self.bound)


@asynccontextmanager
async def job(
    path: Path,
    *,
    provider: VisionProvider | None = None,
    backend: MockBackend | None = None,
    max_steps: int = 10,
    max_commands: int = 128,
    policy: RecoveryPolicy | None = None,
    **limits: Any,
) -> AsyncIterator[JobService]:
    backend = backend or MockBackend(MockTarget())
    task = journal_task(
        max_actions=10, max_model_calls=20, max_model_tokens=1000, max_cost_usd=0.01
    ).model_copy()
    if limits:
        task = task.model_copy(
            update={"budgets": task.budgets.model_copy(update=limits)}
        )
    with Journal(
        path,
        run_id=f"job:{path}",
        target_id=backend._target_id,
        task_version="1",
        task=task,
    ) as journal:
        service = JobService(
            journal,
            backend,
            fixture_operator(backend._target_id),
            provider or ScriptedProvider((decision(),)),
            max_steps=max_steps,
            max_commands=max_commands,
            recovery_policy=policy,
        )
        try:
            yield service
        finally:
            await service.close()


async def settled(service: JobService) -> None:
    assert service._task is not None
    await asyncio.wait_for(asyncio.shield(service._task), 3.0)


async def invoke(
    service: JobService,
    method: Literal["run", "status", "pause", "resume", "cancel", "observe", "action"],
    request: str,
    **kwargs: Any,
) -> dict[str, object]:
    return await service.command(Command(method=method, request_id=request, **kwargs))
