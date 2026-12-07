"""Offline fake loop: catalog completion, CLI pause/resume, real owner SIGKILL.

The fixed wizard coordinates were chosen from public 320x240 PNGs and the public
goal for dev-classic seed 7. They are not DOM/oracle-derived or a vision benchmark.
The restarted pointer policy compares public HID calibration images only.
"""

import argparse
import asyncio
import hashlib
import json
import socket
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from uuid import uuid4

from PIL import Image

from collider_kvm.agent.fake import ScriptedProvider
from collider_kvm.agent.planning import Decision, ProgressContext, ProviderReply
from collider_kvm.contracts import (
    ActionProposal,
    AgentTask,
    Observation,
    Point,
    PointerClick,
    PointerMove,
)
from collider_kvm.control import OperatorContext
from collider_kvm.evaluation.recovery_demo import DemoStart, run_process
from collider_kvm.evaluation.recovery_policy import (
    ImageTemplateAssessor,
    PointerModel,
    calibrate,
)
from collider_kvm.interfaces.local import LocalServer
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime.job import Command, JobService
from collider_kvm.simulator.controller import FRAME_LIMIT, _PipeBackend
from collider_kvm.simulator.faults import (
    FaultEvent,
    FaultSchedule,
    open_fault_simulator,
)
from collider_kvm.simulator.tasks import open_task, task_spec


class TemplateProvider:
    def __init__(self, initial: bytes, completed: bytes) -> None:
        self.assessor = ImageTemplateAssessor(initial, completed)
        self.fingerprint = (
            "offline-pixel-templates:" + hashlib.sha256(initial + completed).hexdigest()
        )
        self.bound = Resources()
        self.timeout_seconds = 5.0

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply:
        assessment = await self.assessor.assess(task=task, observation=observation)
        if mode == "recover":
            text = assessment.model_dump_json()
        else:
            complete = assessment.postcondition == "satisfied"
            proposal = (
                None
                if complete
                else await PointerModel().propose(task=task, observation=observation)
            )
            text = Decision(
                kind="complete" if complete else "action",
                proposal=proposal,
                reason="offline public-pixel template comparison",
            ).model_dump_json()
        return ProviderReply(text=text, usage=Resources())


async def _worker() -> None:
    import pytest
    from pytest_socket import SocketBlockedError

    with pytest.warns(UserWarning, match="A test tried to use socket.socket"):
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                with socket.socket(family, socket.SOCK_STREAM):
                    raise AssertionError("IP guard absent")
            except SocketBlockedError:
                pass
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        config = DemoStart.model_validate_json(await reader.readline())
        backend = _PipeBackend(config.epoch, reader)
        backend._emit("ready", "ip-sockets-blocked")
        operator = OperatorContext(
            target_id=config.target_id,
            phase="offline pointer fixture",
            resource="disposable synthetic hover",
            nondestructive=True,
        )
        from io import BytesIO

        with Image.open(BytesIO(config.initial_png)) as image:
            width, height = image.size
        repeatable = PointerMove(
            point=Point(space="preview", x=width // 4, y=height * 7 // 10)
        )
        policy = RecoveryPolicy(
            base_backoff_seconds=0.01,
            allow_observed_completion=True,
            repeatable_operations=(repeatable,),
        )
        with config.journal() as journal:
            service = JobService(
                journal,
                backend,
                operator,
                TemplateProvider(config.initial_png, config.completed_png),
                recovery_policy=policy,
            )
            try:
                command = Command(
                    method="run" if config.phase == "dispatch" else "resume",
                    request_id=config.phase,
                )
                await service.command(command)
                if service._task is not None:
                    await service._task
                if config.phase == "dispatch":
                    raise AssertionError("parent must kill owner before ACK delivery")
                recovery = journal.recovery.read()
                assert recovery is not None
                completed = json.dumps(
                    {
                        **service.status(),
                        "attempts": recovery.attempts,
                        "retries": recovery.retries,
                    }
                )
            finally:
                await service.close()
            # Parent stops servicing backend RPC after done. Drain/verify native
            # ownership before announcing completion, while RPC is still live.
            backend._emit("done", completed)
    finally:
        transport.close()


def worker_main() -> None:
    asyncio.run(_worker())


async def restart_trace(
    output: Path, phase: Literal["before_apply", "after_apply"]
) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=True)
    initial, completed = await calibrate()
    schedule = FaultSchedule(
        seed=0,
        events=(
            FaultEvent(event_id="outage", kind="disconnect", phase=phase, occurrence=1),
        ),
    )
    async with open_fault_simulator(schedule) as target:
        config = DemoStart(
            path=str((output / "run.sqlite").resolve()),
            run_id=f"agent-restart:{uuid4().hex}",
            target_id=(await target.backend.status()).target_id,
            epoch=uuid4().hex,
            initial_png=initial,
            completed_png=completed,
            phase="dispatch",
        )
        first = await run_process(
            config, target, output / "killed-owner", job_worker=True
        )
        assert first.returncode == -9
        with config.journal() as journal:
            original = journal.actions()[0]
            assert original.acknowledgement is None
            prior_usage = journal.state().usage
        resumed = config.model_copy(update={"phase": "recover", "epoch": uuid4().hex})
        second = await run_process(
            resumed, target, output / "new-owner", job_worker=True
        )
        assert (
            second.returncode == 0
            and second.pid != first.pid
            and second.result is not None
        )
        assert second.result["phase"] == "model_complete"
        with config.journal() as journal:
            assert journal.actions()[0] == original and not journal.unresolved()
            assert journal.state().usage.actions >= prior_usage.actions
            private = await target._session.snapshot()
            assert private.last_pointer is not None
            assert (private.last_pointer.x, private.last_pointer.y) == (161, 337)
            assert private.counter == 0 and private.enabled is False
            report = {
                "phase": phase,
                "success": True,
                "same_target_survived": True,
                "processes": [asdict(first), asdict(second)],
                "original_ack_unchanged": True,
                "usage": journal.state().usage.model_dump(mode="json"),
                "job": journal.jobs.read().model_dump(mode="json"),  # type: ignore[union-attr]
                "independent_oracle": private.model_dump(mode="json"),
            }
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
        return report


class WizardProvider(ScriptedProvider):
    def __init__(self) -> None:
        super().__init__(
            tuple(
                Decision(
                    kind="action",
                    proposal=ActionProposal(
                        operation=PointerClick(point=Point(space="preview", x=x, y=y)),
                        risk="low",
                    ),
                    reason="offline script chosen from public wizard PNG",
                )
                for x, y in ((160, 133), (279, 184), (35, 145), (279, 174), (267, 159))
            )
        )
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.waited = False

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply:
        if mode == "plan" and progress.actions_recorded == 2 and not self.waited:
            self.waited = True
            self.entered.set()
            await self.release.wait()
        return await super().request(
            task=task, observation=observation, progress=progress, mode=mode
        )


async def wizard_trace(output: Path) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=True)
    async with open_task(
        task_spec("setup-wizard", seed=7, variant="dev-classic")
    ) as episode:
        task = episode.agent_task()
        with Journal(
            output / "run.sqlite",
            run_id=f"agent-wizard:{uuid4().hex}",
            target_id=(await episode.backend.status()).target_id,
            task_version="2",
            task=task,
            retain_images=True,
        ) as journal:
            provider = WizardProvider()
            operator = OperatorContext(
                target_id=journal.state().target_id,
                phase="offline wizard fixture",
                resource="disposable synthetic wizard",
                nondestructive=True,
            )
            service = JobService(journal, episode.backend, operator, provider)
            frontends: list[dict[str, Any]] = []
            with TemporaryDirectory(prefix="ckvm-demo-", dir="/tmp") as directory:
                path = Path(directory) / "host.sock"
                server = LocalServer(service, path)
                await server.start()

                async def cli(method: str) -> dict[str, Any]:
                    process = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        "from pytest_socket import disable_socket; disable_socket(allow_unix_socket=True); from collider_kvm.interfaces.cli import main; raise SystemExit(main())",
                        method,
                        "--socket",
                        str(path),
                        "--request-id",
                        method,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    data, errors = await asyncio.wait_for(process.communicate(), 10)
                    assert process.returncode == 0 and not errors, errors.decode()
                    state: dict[str, Any] = json.loads(data)
                    frontends.append(
                        {"pid": process.pid, "method": method, "result": state}
                    )
                    return state

                try:
                    await cli("run")
                    await asyncio.wait_for(provider.entered.wait(), 10)
                    await cli("pause")
                    assert service._task is not None
                    await asyncio.gather(service._task, return_exceptions=True)
                    provider.release.set()
                    while service.provider_pending:
                        await asyncio.sleep(0)
                    await cli("resume")
                    assert service._task is not None
                    await asyncio.wait_for(service._task, 10)
                    status = service.status()
                    assert status["phase"] == "model_complete"
                    frame = await service.executor.observe()
                    (output / "final.png").write_bytes(frame.image_png)
                    grade = await episode.grade()  # Evaluator only, after policy ended.
                    assert grade.status == "succeeded"
                    report = {
                        "success": True,
                        "policy": "offline-fixed-public-PNG-script",
                        "task": task.model_dump(mode="json"),
                        "status": status,
                        "frontend_processes": frontends,
                        "independent_grade": grade.model_dump(mode="json"),
                    }
                    (output / "report.json").write_text(
                        json.dumps(report, indent=2) + "\n"
                    )
                    return report
                finally:
                    provider.release.set()
                    await server.close()
                    await service.close()


async def run_demo(output: Path) -> dict[str, Any]:
    report = {
        "wizard": await wizard_trace(output / "wizard"),
        "before_apply": await restart_trace(output / "before-apply", "before_apply"),
        "after_apply": await restart_trace(output / "after-apply", "after_apply"),
        "success": True,
        "provider": "offline fake; no live model",
        "retention_review": "2026-10-23",
    }
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("artifacts") / f"agent-demo-{uuid4().hex}"
    )
    args = parser.parse_args()
    report = asyncio.run(run_demo(args.output))
    print(
        json.dumps(
            {
                "success": report["success"],
                "evidence": str(args.output.resolve()),
                "provider": report["provider"],
            }
        )
    )
    return 0
