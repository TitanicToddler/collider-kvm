"""Trusted startup configuration. Shipped factories create only offline fixtures."""

import asyncio
import json
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from pydantic import Field

from collider_kvm.agent.fake import ScriptedProvider
from collider_kvm.agent.planning import Decision, json_object
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    ActionProposal,
    AgentTask,
    Backend,
    KeyPress,
    TaskBudgets,
)
from collider_kvm.contracts.base import ContractModel
from collider_kvm.control import ControlError, OperatorContext
from collider_kvm.interfaces.local import LocalServer
from collider_kvm.journal import Journal
from collider_kvm.runtime.job import JobService
from collider_kvm.simulator.tasks import TaskKind, TaskVariant, open_task, task_spec


class HostConfig(ContractModel):
    run_id: str = Field(min_length=1, max_length=128)
    journal: str = Field(min_length=1, max_length=4096)
    backend: Literal["mock", "simulator"] = "mock"
    task_kind: TaskKind = "setup-wizard"
    variant: TaskVariant = "dev-classic"
    seed: int = Field(default=7, ge=0, le=2**32 - 1)
    decisions: tuple[Decision, ...] | None = Field(default=None, max_length=1000)
    max_steps: int = Field(default=20, ge=1, le=1000)
    max_commands: int = Field(default=128, ge=1, le=2048)
    retain_images: bool = False


@asynccontextmanager
async def offline_service(config: HostConfig) -> AsyncIterator[JobService]:
    async def bind(backend: Backend, task: AgentTask, version: str) -> JobService:
        journal = Journal(
            Path(config.journal),
            run_id=config.run_id,
            target_id=(await backend.status()).target_id,
            task_version=version,
            task=task,
            retain_images=config.retain_images,
        )
        try:
            decisions = config.decisions
            if decisions is None:
                if config.backend != "mock":
                    raise ControlError("simulator requires an explicit offline script")
                decisions = (
                    Decision(
                        kind="action",
                        proposal=ActionProposal(
                            operation=KeyPress(key="ENTER"), risk="low"
                        ),
                        reason="offline confirmation",
                    ),
                )
            operator = OperatorContext(
                target_id=journal.state().target_id,
                phase="offline fixture",
                resource="disposable synthetic target",
                nondestructive=True,
            )
            return JobService(
                journal,
                backend,
                operator,
                ScriptedProvider(decisions),
                max_steps=config.max_steps,
                max_commands=config.max_commands,
            )
        except BaseException:
            journal.close()
            raise

    async def release(service: JobService) -> None:
        # A late injected request must settle while its owner/journal remain
        # alive. This factory has no live transport; the embedding rule is shared.
        while True:
            try:
                await service.close()
                break
            except ControlError:
                await asyncio.sleep(0.1)
        service.journal.close()

    if config.backend == "mock":
        task = AgentTask(
            task_id="offline-confirm",
            goal="Confirm the mock target.",
            allowed_actions=("key_press",),
            budgets=TaskBudgets(
                max_actions=10,
                max_duration_seconds=300.0,
                max_model_calls=0,
                max_model_tokens=0,
                max_cost_usd=0.0,
            ),
        )
        service = await bind(MockBackend(MockTarget()), task, "1")
        try:
            yield service
        finally:
            await release(service)
    else:
        spec = task_spec(config.task_kind, seed=config.seed, variant=config.variant)
        async with open_task(spec) as episode:
            service = await bind(
                episode.backend, episode.agent_task(), spec.manifest.task_version
            )
            try:
                yield service
            finally:
                await release(service)


async def serve(config_path: Path, socket: Path) -> None:
    config = HostConfig.model_validate_json(
        json.dumps(json_object(config_path.read_bytes()))
    )
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopped.set)
    try:
        async with offline_service(config) as service:
            server = LocalServer(service, socket)
            await server.start()
            print(
                '{"host":"ready","provider":"offline-script"}',
                file=sys.stderr,
                flush=True,
            )
            try:
                await stopped.wait()
            finally:
                await server.close()
    finally:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)
