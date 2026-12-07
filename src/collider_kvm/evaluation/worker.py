"""Evaluation agent child: public task/backend only; no fixture or grader handle."""

import asyncio
import hashlib
import json
import socket
import sys
import warnings
from pathlib import Path
from typing import Literal

from collider_kvm.agent.fake import ScriptedProvider
from collider_kvm.agent.planning import Decision, ProgressContext, ProviderReply
from collider_kvm.contracts import AgentTask, Observation
from collider_kvm.control import OperatorContext
from collider_kvm.evaluation.manifest import AgentConfig, EvaluationRecord, ModelConfig
from collider_kvm.evaluation.strategies import ContextProvider, visible_button
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.job import Command, JobService
from collider_kvm.simulator.controller import FRAME_LIMIT, _PipeBackend


class WorkerStart(EvaluationRecord):
    epoch: str
    run_id: str
    target_id: str
    journal_path: str
    evidence_path: str
    task: AgentTask
    task_version: str
    model: ModelConfig
    max_steps: int
    restart: bool
    agent: AgentConfig = AgentConfig()


class EvaluationProvider(ScriptedProvider):
    def __init__(self, model: ModelConfig, evidence: Path) -> None:
        if model.kind == "live":
            raise ValueError(
                "D3/D4 unresolved: no authorized live transport or spend cap"
            )
        super().__init__(
            tuple(
                Decision(kind="action", proposal=a, reason="offline public-HID script")
                for a in model.actions
            )
        )
        self.fingerprint = (
            "evaluation-mock:"
            + hashlib.sha256(model.model_dump_json().encode()).hexdigest()
        )
        self.bound = Resources(model_calls=1, model_tokens=1)
        self.evidence = evidence
        self.model = model

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply:
        image = hashlib.sha256(observation.image_png).hexdigest()
        (self.evidence / f"{image}.png").write_bytes(observation.image_png)
        with (self.evidence / "provider-requests.jsonl").open("a") as log:
            log.write(
                json.dumps(
                    {
                        "mode": mode,
                        "task": task.model_dump(mode="json"),
                        "progress": progress.model_dump(mode="json"),
                        "observation": observation.model_dump(
                            mode="json", exclude={"image_png"}
                        ),
                        "image": f"{image}.png",
                    }
                )
                + "\n"
            )
        if self.model.kind == "visible-button" and mode == "plan":
            result = ProviderReply(
                visible_button(observation).model_dump_json(), self.bound
            )
        else:
            result = await super().request(
                task=task, observation=observation, progress=progress, mode=mode
            )
        return ProviderReply(result.text, self.bound)


async def worker() -> None:
    # The launcher installs this before *any* application import. Verify it too.
    from pytest_socket import SocketBlockedError

    with warnings.catch_warnings(record=True):
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                socket.socket(family)
            except SocketBlockedError:
                pass
            else:
                raise AssertionError("evaluation child IP socket guard absent")
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        start = WorkerStart.model_validate_json(await reader.readline())
        backend = _PipeBackend(start.epoch, reader)
        backend._emit("ready", "ip-sockets-blocked")
        operator = OperatorContext(
            target_id=start.target_id,
            phase="offline evaluation",
            resource="disposable synthetic task",
            nondestructive=True,
        )
        provider = EvaluationProvider(start.model, Path(start.evidence_path))
        with Journal(
            Path(start.journal_path),
            run_id=start.run_id,
            target_id=start.target_id,
            task_version=start.task_version,
            task=start.task,
            retain_images=True,
        ) as journal:
            service = JobService(
                journal,
                backend,
                operator,
                ContextProvider(
                    provider,
                    start.agent,
                    len(journal.actions()),
                    Path(start.evidence_path) / "context-audit.jsonl",
                    start.epoch,
                ),
                max_steps=start.max_steps,
                max_commands=128,
                recovery_policy=RecoveryPolicy(base_backoff_seconds=0.01),
            )
            try:
                await service.command(
                    Command(
                        method="pause"
                        if start.model.kind == "pause"
                        else "resume"
                        if start.restart
                        else "run",
                        request_id=f"attempt:{start.epoch}",
                    )
                )
                if service._task is not None:
                    await service._task
                result = service.status()
            finally:
                await service.close()
            backend._emit("done", json.dumps(result))
    finally:
        transport.close()


def main() -> None:
    asyncio.run(worker())
