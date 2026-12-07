"""F1: an own resume must never adopt another host controller's epoch."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.interfaces.local import LocalServer, call
from collider_kvm.runtime.job import Command
from tests.agent_helpers import job
from tests.test_job_control_regressions import POLICY, EffectThenWait, RecoveryProvider


def host_change(target: str, event: str, evidence: Path) -> None:
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pytest_socket import disable_socket; disable_socket(allow_unix_socket=True); from tests.job_epoch_host import main; main()",
            target,
            event,
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    evidence.with_suffix(".stdout").write_text(child.stdout)
    evidence.with_suffix(".stderr").write_text(child.stderr)
    assert child.returncode == 0 and not child.stderr, child.stderr
    data = json.loads(child.stdout)
    assert data["guarded"] and data["pid"] != os.getpid()


@pytest.mark.parametrize(
    "pending,event,boundary",
    [
        (pending, event, boundary)
        for pending in (False, True)
        for event in ("phase", "cycle", "pause", "takeover", "cancel")
        for boundary in ("before-transfer", "after-transfer")
    ]
    + [
        (True, event, "reconcile-entry")
        for event in ("phase", "cycle", "pause", "takeover", "cancel")
    ]
    + [
        (False, event, "loop-entry")
        for event in ("phase", "cycle", "pause", "takeover", "cancel")
    ],
)
def test_f1_resume_rejects_later_host_epoch_before_input_or_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pending: bool,
    event: str,
    boundary: str,
) -> None:
    async def scenario(socket: Path) -> None:
        backend = EffectThenWait() if pending else MockBackend(MockTarget())
        provider = RecoveryProvider()
        async with job(
            tmp_path / "journal", backend=backend, provider=provider, policy=POLICY
        ) as service:
            server = LocalServer(service, socket)
            await server.start()
            try:
                if pending:
                    await call(socket, Command(method="run", request_id="initial"))
                    assert isinstance(backend, EffectThenWait)
                    await backend.entered.wait()
                await call(socket, Command(method="pause", request_id="own-pause"))
                if service._task is not None:
                    await asyncio.gather(service._task, return_exceptions=True)
                original = service.journal.actions()
                before = service.operator.ledger.state()

                def change() -> None:
                    host_change(service.operator.target_id, event, tmp_path / "host")

                if boundary == "before-transfer":
                    change()
                elif boundary == "after-transfer":
                    transfer = service.operator.ledger.resume_agent_pause

                    def interleave(**kwargs: Any) -> object:
                        result = transfer(**kwargs)
                        change()
                        return result

                    monkeypatch.setattr(
                        service.operator.ledger, "resume_agent_pause", interleave
                    )
                elif boundary == "reconcile-entry":
                    reconcile = service.executor.reconcile

                    async def interleave_reconcile(**kwargs: Any) -> object:
                        change()
                        return await reconcile(**kwargs)

                    monkeypatch.setattr(
                        service.executor, "reconcile", interleave_reconcile
                    )
                else:
                    start = service._start

                    def interleave_start(*args: Any, **kwargs: Any) -> object:
                        change()
                        return start(*args, **kwargs)

                    monkeypatch.setattr(service, "_start", interleave_start)
                response = await call(
                    socket, Command(method="resume", request_id="resume")
                )
                if service._task is not None and not service._task.done():
                    await asyncio.wait_for(service._task, 3)
                after = service.operator.ledger.state()
                report = {
                    "pending": pending,
                    "event": event,
                    "boundary": boundary,
                    "before": before,
                    "after": after,
                    "response": response,
                    "status": service.status(),
                    "inputs": len(backend._target.received_keys),
                    "assessments": provider.recovery_calls,
                    "original_ack_unchanged": service.journal.actions() == original,
                }
                (tmp_path / "report.json").write_text(
                    json.dumps(report, indent=2) + "\n"
                )
                assert response.get("code") == "request_denied"
                assert len(backend._target.received_keys) == int(pending)
                assert provider.recovery_calls == 0
                assert after[2] == before[2] and len(
                    service.journal.unresolved()
                ) == int(pending)
                assert service.journal.actions() == original
                if boundary != "reconcile-entry":
                    assert service.status()["phase"] == "paused"
                service.store.validate()
            finally:
                await server.close()

    with TemporaryDirectory(prefix="ckvm-e-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root) / "s"))


@pytest.mark.parametrize("manual", [False, True])
def test_f1_preparation_cannot_replace_the_admitted_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool
) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        async with job(tmp_path / "journal", backend=backend) as service:
            if manual:
                view = await service.command(
                    Command(method="observe", request_id="view")
                )
                prepare = service.executor.prepare_action

                async def interleave_prepare(**kwargs: Any) -> object:
                    host_change(service.operator.target_id, "phase", tmp_path / "host")
                    return await prepare(**kwargs)

                monkeypatch.setattr(
                    service.executor, "prepare_action", interleave_prepare
                )
                from tests.agent_helpers import decision

                response = await service.command(
                    Command(
                        method="action",
                        request_id="action",
                        proposal=decision().proposal,
                        observation_id=str(view["observation_id"]),
                    )
                )
                assert response.get("code") == "request_denied"
            else:
                model = service._model

                def interleave_model(*args: Any, **kwargs: Any) -> object:
                    host_change(service.operator.target_id, "phase", tmp_path / "host")
                    return model(*args, **kwargs)

                monkeypatch.setattr(service, "_model", interleave_model)
                await service.command(Command(method="run", request_id="run"))
                assert service._task is not None
                await service._task
            assert len(backend._target.received_keys) == 0
            assert not service.journal.actions()
            assert service.status()["steps"] == 1  # Already admitted; no refund.

    asyncio.run(scenario())


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
def test_f1_normal_and_reopened_own_pause_recovery(
    tmp_path: Path, pending: bool, reopen: bool
) -> None:
    async def scenario() -> None:
        backend = EffectThenWait() if pending else MockBackend(MockTarget())
        provider = RecoveryProvider()
        path = tmp_path / "journal"
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as service:
            if pending:
                await service.command(Command(method="run", request_id="initial"))
                assert isinstance(backend, EffectThenWait)
                await backend.entered.wait()
            await service.command(Command(method="pause", request_id="pause"))
            if service._task is not None:
                await asyncio.gather(service._task, return_exceptions=True)
            original = service.journal.actions()
            if not reopen:
                await service.command(Command(method="resume", request_id="resume"))
                if service._task is not None and not service._task.done():
                    await service._task
                assert service.status()["phase"] == "model_complete"
        if reopen:
            async with job(
                path, backend=backend, provider=provider, policy=POLICY
            ) as service:
                await service.command(Command(method="resume", request_id="resume"))
                if service._task is not None and not service._task.done():
                    await service._task
                assert service.status()["phase"] == "model_complete"
                assert service.journal.actions()[: len(original)] == original
                state = service.store.read()
                assert state is not None and state.resume_epoch is None
        assert len(
            backend._target.received_keys
        ) == 1 and provider.recovery_calls == int(pending)

    asyncio.run(scenario())


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
def test_f1_committed_or_repaired_transfer_returns_only_its_epoch(
    tmp_path: Path, pending: bool, reopen: bool
) -> None:
    async def scenario() -> None:
        backend = EffectThenWait() if pending else MockBackend(MockTarget())
        provider = RecoveryProvider()
        path = tmp_path / "journal"
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as service:
            if pending:
                await service.command(Command(method="run", request_id="initial"))
                assert isinstance(backend, EffectThenWait)
                await backend.entered.wait()
            await service.command(Command(method="pause", request_id="pause"))
            if service._task is not None:
                await asyncio.gather(service._task, return_exceptions=True)
            state = service.store.read()
            assert (
                state is not None
                and state.pause_scope is not None
                and state.pause_token is not None
                and state.pause_epoch is not None
            )
            marker = service.operator.ledger.state()[2]
            for _ in range(2):
                assert (
                    service.operator.ledger.resume_agent_pause(
                        token=state.pause_token,
                        epoch=state.pause_epoch,
                        scope=state.pause_scope,
                        marker=marker,
                    )
                    == state.pause_epoch + 1
                )
                assert service.operator.ledger.state() == (
                    "running",
                    state.pause_epoch + 1,
                    marker,
                )
            original = service.journal.actions()
            if not reopen:
                await service.command(Command(method="resume", request_id="resume"))
                if service._task is not None and not service._task.done():
                    await service._task
                assert service.status()["phase"] == "model_complete"
        if reopen:
            async with job(
                path, backend=backend, provider=provider, policy=POLICY
            ) as service:
                await service.command(Command(method="resume", request_id="resume"))
                if service._task is not None and not service._task.done():
                    await service._task
                assert (
                    service.status()["phase"] == "model_complete"
                    and service.journal.actions()[: len(original)] == original
                )
        assert len(
            backend._target.received_keys
        ) == 1 and provider.recovery_calls == int(pending)

    asyncio.run(scenario())


@pytest.mark.parametrize("changed_host", [False, True])
def test_f1_interrupted_recovery_admission_keeps_epoch_across_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_host: bool
) -> None:
    async def scenario() -> None:
        backend, provider = EffectThenWait(), RecoveryProvider()
        path = tmp_path / "journal"
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as service:
            await service.command(Command(method="run", request_id="initial"))
            await backend.entered.wait()
            await service.command(Command(method="pause", request_id="pause"))
            assert service._task is not None
            await asyncio.gather(service._task, return_exceptions=True)
            original = service.journal.actions()

            async def interrupted(**kwargs: Any) -> object:
                raise ConnectionError(
                    "simulate owner loss after journal transition, before recovery entry"
                )

            monkeypatch.setattr(service.executor, "reconcile", interrupted)
            assert (
                await service.command(
                    Command(method="resume", request_id="interrupted")
                )
            )["code"] == "request_denied"
            state = service.store.read()
            assert (
                state is not None
                and state.resume_epoch == 2
                and state.recovery_required
            )
        if changed_host:
            host_change(backend._target_id, "phase", tmp_path / "host")
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as service:
            response = await service.command(
                Command(method="resume", request_id="reopened")
            )
            if changed_host:
                assert (
                    response.get("code") == "request_denied"
                    and provider.recovery_calls == 0
                )
                assert (
                    service.operator.ledger.state()[2] is not None
                    and service.journal.unresolved()
                )
            else:
                assert (
                    response["phase"] == "model_complete"
                    and provider.recovery_calls == 1
                )
            assert (
                service.journal.actions() == original
                and len(backend._target.received_keys) == 1
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("changed_host", [False, True])
def test_f1_recovered_loop_handoff_gate_survives_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_host: bool
) -> None:
    async def scenario() -> None:
        from collider_kvm.agent.planning import ProgressContext, ProviderReply
        from collider_kvm.agent.recovery import RecoveryAssessment
        from collider_kvm.contracts import (
            Acknowledgement,
            Action,
            AgentTask,
            KeyPress,
            Observation,
        )
        from collider_kvm.journal.models import Resources
        from tests.agent_helpers import decision
        from tests.test_recovery import VerifiedTestBackend

        class BeforeEffect(VerifiedTestBackend):
            def __init__(self) -> None:
                super().__init__(MockTarget())
                self.entered = asyncio.Event()
                self.calls = 0

            async def send(self, action: Action) -> Acknowledgement:
                self.calls += 1
                if self.calls == 1:
                    self.entered.set()
                    await asyncio.Event().wait()
                return await super().send(action)

        class RetryProvider(RecoveryProvider):
            def __init__(self) -> None:
                super().__init__()
                self.decisions = (decision(), decision())

            async def request(
                self,
                *,
                task: AgentTask,
                observation: Observation,
                progress: ProgressContext,
                mode: Any,
            ) -> ProviderReply:
                if mode != "recover":
                    return await super().request(
                        task=task, observation=observation, progress=progress, mode=mode
                    )
                self.recovery_calls += 1
                return ProviderReply(
                    RecoveryAssessment(
                        postcondition="not_satisfied",
                        progress_key="before-effect",
                        reason="synthetic repeatable key control",
                    ).model_dump_json(),
                    Resources(),
                )

        backend, provider = BeforeEffect(), RetryProvider()
        policy = POLICY.model_copy(
            update={"repeatable_operations": (KeyPress(key="ENTER"),)}
        )
        path = tmp_path / "journal"
        async with job(
            path, backend=backend, provider=provider, policy=policy
        ) as service:
            await service.command(Command(method="run", request_id="initial"))
            await backend.entered.wait()
            await service.command(Command(method="pause", request_id="pause"))
            assert service._task is not None
            await asyncio.gather(service._task, return_exceptions=True)
            original = service.journal.actions()
            start = service._start

            def interleave(*args: Any, **kwargs: Any) -> object:
                if changed_host:
                    host_change(service.operator.target_id, "phase", tmp_path / "host")
                    return start(*args, **kwargs)
                raise ConnectionError("simulate owner loss before loop admission")

            monkeypatch.setattr(service, "_start", interleave)
            response = await service.command(
                Command(method="resume", request_id="handoff")
            )
            assert response.get("code") == "request_denied"
            assert (
                provider.recovery_calls == 1 and len(backend._target.received_keys) == 0
            )
            state = service.store.read()
            assert (
                state is not None and state.phase == "ready" and state.resume_epoch == 2
            )
        async with job(
            path, backend=backend, provider=provider, policy=policy
        ) as service:
            if changed_host:
                for method in ("run", "resume", "pause"):
                    assert (
                        await service.command(
                            Command.model_validate(
                                {"method": method, "request_id": "new-" + method}
                            )
                        )
                    ).get("code") == "request_denied"
                view = await service.command(
                    Command(method="observe", request_id="view")
                )
                assert (
                    await service.command(
                        Command(
                            method="action",
                            request_id="action",
                            proposal=decision().proposal,
                            observation_id=str(view["observation_id"]),
                        )
                    )
                ).get("code") == "request_denied"
                assert (
                    len(backend._target.received_keys) == 0
                    and provider.recovery_calls == 1
                )
            else:
                await service.command(Command(method="resume", request_id="reopen"))
                assert service._task is not None
                await service._task
                assert (
                    service.status()["phase"] == "model_complete"
                    and len(backend._target.received_keys) == 1
                )
            assert service.journal.actions()[: len(original)] == original

    asyncio.run(scenario())


def test_f1_expected_recovery_epoch_is_optional_for_legacy_callers(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        from collider_kvm.control import ControlError
        from tests.test_job_control_regressions import LostAck

        backend, provider = LostAck(MockTarget()), RecoveryProvider()
        async with job(
            tmp_path / "journal", backend=backend, provider=provider, policy=POLICY
        ) as service:
            await service.command(Command(method="run", request_id="initial"))
            assert service._task is not None
            await service._task
            original = service.journal.actions()
            before = service.operator.ledger.state()
            with pytest.raises(ControlError):
                await service.executor.reconcile(
                    assessor=service._assessor(),
                    policy=POLICY,
                    model_bound=provider.bound,
                    expected_epoch=before[1] + 1,
                )
            assert (
                service.operator.ledger.state() == before
                and service.journal.recovery.read() is None
                and provider.recovery_calls == 0
            )
            result = await service.executor.reconcile(
                assessor=service._assessor(), policy=POLICY, model_bound=provider.bound
            )
            assert (
                result.disposition == "observed_completion"
                and provider.recovery_calls == 1
            )
            assert (
                service.journal.actions() == original
                and len(backend._target.received_keys) == 1
            )

    asyncio.run(scenario())
