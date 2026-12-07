"""R1–R4: execution ownership and exact own-pause recovery, synthetic only."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pytest

from collider_kvm.agent.fake import ScriptedProvider
from collider_kvm.agent.planning import ProgressContext, ProviderReply
from collider_kvm.agent.recovery import RecoveryAssessment
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import Acknowledgement, Action, AgentTask, Observation
from collider_kvm.control import ControlError
from collider_kvm.journal.models import Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from tests.agent_helpers import WaitingProvider, decision, invoke, job, settled
from tests.test_recovery import VerifiedTestBackend

POLICY = RecoveryPolicy(allow_observed_completion=True, base_backoff_seconds=0.0)


class EffectThenWait(VerifiedTestBackend):
    def __init__(self) -> None:
        super().__init__(MockTarget())
        self.entered = asyncio.Event()

    async def send(self, action: Action) -> Acknowledgement:
        reply = await super().send(action)
        self.entered.set()
        await asyncio.Event().wait()
        return reply


class LostAck(VerifiedTestBackend):
    async def send(self, action: Action) -> Acknowledgement:
        await super().send(action)
        raise ConnectionError("synthetic applied effect with lost ACK")


class RecoveryProvider(ScriptedProvider):
    def __init__(self, *, wait: bool = False) -> None:
        super().__init__((decision(),))
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.recovery_calls = 0
        if not wait:
            self.release.set()

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply:
        if mode != "recover":
            return await super().request(
                task=task, observation=observation, progress=progress, mode=mode
            )
        self.recovery_calls += 1
        self.entered.set()
        await self.release.wait()
        return ProviderReply(
            RecoveryAssessment(
                postcondition="satisfied",
                progress_key="test-only-image",
                reason="controlled synthetic assessment, no hardware attestation",
            ).model_dump_json(),
            Resources(),
        )


async def until(predicate: Callable[[], bool]) -> None:
    # Tests below use explicit events for input; this helper only drains ownership.
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("method", ["observe", "action", "run", "resume"])
@pytest.mark.parametrize("manual", [False, True])
def test_r1_rejected_client_cannot_poison_owner_or_disable_pause(
    tmp_path: Path, method: Literal["observe", "action", "run", "resume"], manual: bool
) -> None:
    async def scenario() -> None:
        provider = WaitingProvider(charged=True, timeout=5)
        backend = EffectThenWait() if manual else MockBackend(MockTarget())
        async with job(tmp_path / "run", backend=backend, provider=provider) as service:
            work: asyncio.Task[dict[str, object]] | None = None
            try:
                if manual:
                    view = await invoke(service, "observe", "view")
                    work = asyncio.create_task(
                        invoke(
                            service,
                            "action",
                            "owner",
                            proposal=decision().proposal,
                            observation_id=view["observation_id"],
                        )
                    )
                    assert isinstance(backend, EffectThenWait)
                    await backend.entered.wait()
                else:
                    await invoke(service, "run", "owner")
                    await provider.entered.wait()
                rejected = await invoke(
                    service,
                    method,
                    "rejected",
                    **(
                        {
                            "proposal": decision().proposal,
                            "observation_id": "not-current",
                        }
                        if method == "action"
                        else {}
                    ),
                )
                assert rejected["code"] == "request_denied"
                assert service.status()["phase"] == "working"
                assert rejected == await invoke(
                    service,
                    method,
                    "rejected",
                    **(
                        {
                            "proposal": decision().proposal,
                            "observation_id": "not-current",
                        }
                        if method == "action"
                        else {}
                    ),
                )
                before = service.operator.ledger.state()[1]
                assert (await invoke(service, "pause", "stop"))["phase"] == "paused"
                assert service.operator.ledger.state()[1] > before
            finally:
                provider.release.set()
                if work is not None:
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
                if service._task is not None:
                    await asyncio.gather(service._task, return_exceptions=True)
            assert len(backend._target.received_keys) == (1 if manual else 0)
            service.store.validate()

    asyncio.run(scenario())


def test_r2_run_during_standalone_observation_is_recoverable_rejection(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        class SlowView(MockBackend):
            def __init__(self) -> None:
                super().__init__(MockTarget())
                self.entered, self.release = asyncio.Event(), asyncio.Event()

            async def observe(self) -> Observation:
                self.entered.set()
                await self.release.wait()
                return await super().observe()

        backend = SlowView()
        async with job(tmp_path / "run", backend=backend) as service:
            observing = asyncio.create_task(invoke(service, "observe", "view"))
            await backend.entered.wait()
            try:
                assert (await invoke(service, "run", "busy"))[
                    "code"
                ] == "request_denied"
                assert (
                    service.status()["phase"] == "ready"
                    and service.status()["steps"] == 0
                )
            finally:
                backend.release.set()
                await observing
            await invoke(service, "run", "fresh")
            await settled(service)
            assert service.status()["phase"] == "model_complete"

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["pause", "takeover", "cancel"])
@pytest.mark.parametrize("after_admission", [False, True])
def test_r2_host_stop_never_consumes_a_step_or_terminalizes_admission(
    tmp_path: Path, stop: str, after_admission: bool
) -> None:
    async def scenario() -> None:
        async with job(tmp_path / "run") as service:
            if after_admission:
                await invoke(service, "run", "admitted")
            getattr(service.operator, stop)()
            if after_admission:
                await settled(service)
            else:
                assert (await invoke(service, "run", "stopped"))[
                    "code"
                ] == "request_denied"
            assert (
                service.status()["phase"] == "ready" and service.status()["steps"] == 0
            )
            assert service.operator.ledger.state()[0] != "running"
            service.operator.resume()  # Explicit trusted host action, never a job tool.
            await invoke(service, "run", "fresh")
            await settled(service)
            assert service.status()["phase"] == "model_complete"

    asyncio.run(scenario())


def test_r3_active_reconciliation_can_pause_and_late_reply_cannot_settle(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RecoveryProvider(wait=True)
        backend = LostAck(MockTarget())
        async with job(
            tmp_path / "run", backend=backend, provider=provider, policy=POLICY
        ) as service:
            await invoke(service, "run", "start")
            await settled(service)
            original = service.journal.actions()[0]
            recovery = asyncio.create_task(invoke(service, "resume", "recover"))
            await provider.entered.wait()
            try:
                epoch = service.operator.ledger.state()[1]
                assert (await invoke(service, "pause", "stop"))["phase"] == "paused"
                assert service.operator.ledger.state()[1] > epoch
                assert service.provider_pending
            finally:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
                provider.release.set()
                await until(lambda: not service.provider_pending)
            assert (
                service.journal.actions()[0] == original
                and service.journal.unresolved()
            )
            assert (await invoke(service, "resume", "fresh"))[
                "phase"
            ] == "model_complete"
            assert len(backend._target.received_keys) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("closing", [False, True])
def test_r4_own_pause_or_close_can_reconcile_after_reopen(
    tmp_path: Path, closing: bool
) -> None:
    async def scenario() -> None:
        backend, provider = EffectThenWait(), RecoveryProvider()
        path = tmp_path / "run"
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as service:
            await invoke(service, "run", "start")
            await backend.entered.wait()
            if closing:
                await service.close()
            else:
                await invoke(service, "pause", "stop")
                assert service._task is not None
                await asyncio.gather(service._task, return_exceptions=True)
            original = service.journal.actions()[0]
            assert (
                service.status()["phase"] == "paused" and service.journal.unresolved()
            )
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as reopened:
            result = await invoke(reopened, "resume", "resume")
            assert result["phase"] == "model_complete" and provider.recovery_calls == 1
            assert (
                reopened.journal.actions()[0] == original
                and not reopened.journal.unresolved()
            )
            assert len(backend._target.received_keys) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["pause", "takeover", "cancel", "phase", "resume"])
@pytest.mark.parametrize("transferred", [False, True])
def test_r4_own_pause_cannot_clear_new_host_control(
    tmp_path: Path, change: str, transferred: bool
) -> None:
    async def scenario() -> None:
        backend, provider = EffectThenWait(), RecoveryProvider()
        async with job(
            tmp_path / "run", backend=backend, provider=provider, policy=POLICY
        ) as service:
            await invoke(service, "run", "start")
            await backend.entered.wait()
            await invoke(service, "pause", "stop")
            assert service._task is not None
            await asyncio.gather(service._task, return_exceptions=True)
            original = service.journal.actions()[0]
            if transferred:
                state = service.store.read()
                assert (
                    state is not None
                    and state.pause_scope is not None
                    and state.pause_epoch is not None
                    and state.pause_token is not None
                )
                service.operator.ledger.resume_agent_pause(
                    token=state.pause_token,
                    epoch=state.pause_epoch,
                    scope=state.pause_scope,
                    marker=service.operator.ledger.state()[2],
                )
            if change == "phase":
                service.operator.set_phase(phase="other", resource="other")
            else:
                getattr(service.operator, change)()
            control = service.operator.ledger.state()
            assert (await invoke(service, "resume", "denied"))[
                "code"
            ] == "request_denied"
            assert (
                service.operator.ledger.state() == control
                and provider.recovery_calls == 0
            )
            assert (
                service.journal.actions()[0] == original
                and service.journal.unresolved()
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "field",
    [
        "run_id",
        "target_id",
        "journal",
        "binding",
        "marker",
        "action",
        "claim_epoch",
        "token",
        "epoch",
    ],
)
def test_r4_mismatched_pause_provenance_never_enters_recovery(
    tmp_path: Path, field: str
) -> None:
    async def scenario() -> None:
        backend, provider = EffectThenWait(), RecoveryProvider()
        async with job(
            tmp_path / "run", backend=backend, provider=provider, policy=POLICY
        ) as service:
            await invoke(service, "run", "start")
            await backend.entered.wait()
            await invoke(service, "pause", "stop")
            assert service._task is not None
            await asyncio.gather(service._task, return_exceptions=True)
            state = service.store.read()
            assert state is not None and state.pause_scope is not None
            scope = state.pause_scope
            if field not in {"token", "epoch"}:
                value: object = "other"
                if field == "claim_epoch":
                    value = 999
                elif field == "action":
                    assert scope.action is not None
                    value = scope.action.model_copy(update={"action_id": "other"})
                scope = scope.model_copy(update={field: value})
            service.store.update(
                phase="paused",
                reason="test-only provenance mutation",
                pause_scope=scope,
                pause_token="other" if field == "token" else state.pause_token,
                pause_epoch=999 if field == "epoch" else state.pause_epoch,
            )
            before = service.operator.ledger.state()
            original = service.journal.actions()[0]
            assert (await invoke(service, "resume", "denied"))[
                "code"
            ] == "request_denied"
            assert (
                provider.recovery_calls == 0
                and service.operator.ledger.state() == before
            )
            assert (
                service.journal.actions()[0] == original
                and service.journal.unresolved()
            )

    asyncio.run(scenario())


def test_r4_committed_transfer_can_repair_after_reopen_without_redeeming_twice(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        backend, provider = EffectThenWait(), RecoveryProvider()
        path = tmp_path / "run"
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as service:
            await invoke(service, "run", "start")
            await backend.entered.wait()
            await invoke(service, "pause", "stop")
            assert service._task is not None
            await asyncio.gather(service._task, return_exceptions=True)
            state = service.store.read()
            assert (
                state is not None
                and state.pause_scope is not None
                and state.pause_epoch is not None
                and state.pause_token is not None
            )
            service.operator.ledger.resume_agent_pause(
                token=state.pause_token,
                epoch=state.pause_epoch,
                scope=state.pause_scope,
                marker=service.operator.ledger.state()[2],
            )
            # Exact target transfer commit survives before the job phase write.
            epoch = service.operator.ledger.state()[1]
            original = service.journal.actions()[0]
        async with job(
            path, backend=backend, provider=provider, policy=POLICY
        ) as reopened:
            assert (await invoke(reopened, "resume", "recover"))[
                "phase"
            ] == "model_complete"
            assert reopened.operator.ledger.state()[1] == epoch
            assert (
                reopened.journal.actions()[0] == original
                and len(backend._target.received_keys) == 1
            )
            reopened.operator.pause()
            with pytest.raises(ControlError):
                reopened.operator.ledger.resume_agent_pause(
                    token=state.pause_token,
                    epoch=state.pause_epoch,
                    scope=state.pause_scope,
                    marker=None,
                )

    asyncio.run(scenario())


def test_immediate_pause_releases_unstarted_loop_admission(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with job(tmp_path / "run") as service:
            await invoke(service, "run", "start")
            await invoke(service, "pause", "stop")
            assert service._task is not None
            await asyncio.gather(service._task, return_exceptions=True)
            await until(lambda: service._active is None)
            assert service.status()["steps"] == 0
            await invoke(service, "resume", "resume")
            await settled(service)
            assert service.status()["phase"] == "model_complete"

    asyncio.run(scenario())


def test_r3_pause_at_safe_continuation_dispatch_preserves_both_intents(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        class ContinuationBackend(EffectThenWait):
            calls = 0

            async def send(self, action: Action) -> Acknowledgement:
                self.calls += 1
                if self.calls == 1:
                    raise ConnectionError("synthetic before-application lost reply")
                return await super().send(action)

        class ContinuationProvider(RecoveryProvider):
            async def request(
                self,
                *,
                task: AgentTask,
                observation: Observation,
                progress: ProgressContext,
                mode: Literal["plan", "recover"],
            ) -> ProviderReply:
                if mode == "plan":
                    return ProviderReply(decision().model_dump_json(), Resources())
                self.recovery_calls += 1
                return ProviderReply(
                    RecoveryAssessment(
                        postcondition="not_satisfied"
                        if self.recovery_calls == 1
                        else "satisfied",
                        progress_key=f"controlled-{self.recovery_calls}",
                        reason="synthetic continuation control",
                    ).model_dump_json(),
                    Resources(),
                )

        from collider_kvm.contracts import KeyPress

        backend, provider = ContinuationBackend(), ContinuationProvider()
        policy = POLICY.model_copy(
            update={"repeatable_operations": (KeyPress(key="ENTER"),)}
        )
        async with job(
            tmp_path / "run", backend=backend, provider=provider, policy=policy
        ) as service:
            await invoke(service, "run", "start")
            await settled(service)
            original = service.journal.actions()[0]
            await invoke(service, "resume", "retry")
            await backend.entered.wait()
            assert service.status()["active_operation"] == "loop"
            await invoke(service, "pause", "stop")
            assert service._task is not None
            await asyncio.gather(service._task, return_exceptions=True)
            continuation = service.journal.actions()[1]
            assert service.status()["recovery_required"] is True
            assert (await invoke(service, "resume", "reconcile-continuation"))[
                "phase"
            ] == "model_complete"
            assert (
                service.journal.actions() == (original, continuation)
                and not service.journal.unresolved()
            )
            assert backend.calls == 2 and len(backend._target.received_keys) == 1
            recovery = service.journal.recovery.read()
            assert recovery is not None and recovery.retries == 1
            assert service.journal.state().usage.actions == 2

    asyncio.run(scenario())


def test_trusted_prepared_continuation_is_owned_and_consequential_recovery_stays_gated(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        backend = EffectThenWait()

        class ConsequentialProvider(RecoveryProvider):
            def __init__(self) -> None:
                super().__init__()
                self.decisions = (decision(risk="consequential"),)

        async with job(
            tmp_path / "run",
            backend=backend,
            provider=ConsequentialProvider(),
            policy=POLICY,
        ) as service:
            await invoke(service, "run", "start")
            await settled(service)
            prepared = service._prepared
            assert prepared is not None
            work = asyncio.create_task(service.host_approve(prepared.action.action_id))
            await backend.entered.wait()
            assert (await invoke(service, "observe", "denied"))[
                "code"
            ] == "request_denied"
            assert (await invoke(service, "pause", "stop"))["phase"] == "paused"
            await asyncio.gather(work, return_exceptions=True)
            original = service.journal.actions()[0]
            assert (await invoke(service, "resume", "recover"))[
                "phase"
            ] == "operator_required"
            assert (
                service.journal.actions()[0] == original
                and service.journal.unresolved()
            )
            assert (
                len(backend._target.received_keys) == 1
                and service.status()["steps"] == 1
            )

    asyncio.run(scenario())


def test_close_unknown_native_settlement_retains_host_for_retry(tmp_path: Path) -> None:
    async def scenario() -> None:
        class UnknownIdle(MockBackend):
            unavailable = True

            async def _input_idle(self) -> bool:
                if self.unavailable:
                    raise TimeoutError("synthetic unavailable settlement status")
                return await super()._input_idle()

        backend = UnknownIdle(MockTarget())
        async with job(tmp_path / "run", backend=backend) as service:
            try:
                with pytest.raises(ControlError, match="native settlement unavailable"):
                    await service.close()
                service.journal._owner.check()
            finally:
                backend.unavailable = False
            await service.close()

    asyncio.run(scenario())
