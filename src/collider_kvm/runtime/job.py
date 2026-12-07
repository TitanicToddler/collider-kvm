"""One host-owned bounded job shared by the loop, CLI and MCP interfaces."""

import asyncio
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, Self
from uuid import uuid4

from pydantic import Field, model_validator

from collider_kvm.agent import Model
from collider_kvm.agent.planning import (
    Decision,
    ModelComplete,
    ProgressContext,
    ProviderFailure,
    ProviderReply,
    PublicStep,
    VisionProvider,
    json_object,
)
from collider_kvm.agent.recovery import RecoveryAssessment, RecoveryAssessor
from collider_kvm.contracts import ActionProposal, AgentTask, Backend, Observation
from collider_kvm.contracts.base import ContractModel
from collider_kvm.control import (
    ApprovalRequired,
    ControlError,
    OperatorContext,
    input_idle,
)
from collider_kvm.journal import Journal
from collider_kvm.journal.jobs import JobPolicy, JobStatePhase
from collider_kvm.journal.models import AgentPauseBinding, BudgetExceeded, Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime import PreparedStep, StepResult
from collider_kvm.runtime.durable import DurableExecutor


class Command(ContractModel):
    method: Literal["run", "status", "pause", "resume", "cancel", "observe", "action"]
    request_id: str = Field(min_length=1, max_length=128)
    proposal: ActionProposal | None = None
    observation_id: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def action_only(self) -> Self:
        if self.method == "action":
            if self.proposal is None or self.observation_id is None:
                raise ValueError("action needs proposal and observation ID")
        elif self.proposal is not None or self.observation_id is not None:
            raise ValueError("unexpected action arguments")
        return self


@dataclass(eq=False)
class Execution:
    kind: Literal["loop", "action", "observe", "reconcile"]
    epoch: int
    task: asyncio.Task[Any] | None
    charged: bool = False


class JobService:
    def __init__(
        self,
        journal: Journal,
        backend: Backend,
        operator: OperatorContext,
        provider: VisionProvider,
        *,
        max_steps: int = 20,
        max_commands: int = 128,
        recovery_policy: RecoveryPolicy | None = None,
    ) -> None:
        if operator.target_id != journal.state().target_id:
            raise ControlError("job operator target mismatch")
        self.journal, self.backend, self.operator, self.provider = (
            journal,
            backend,
            operator,
            provider,
        )
        self.executor = DurableExecutor(journal, backend, operator=operator)
        self.store = journal.jobs
        self.recovery_policy = RecoveryPolicy.model_validate(
            recovery_policy or RecoveryPolicy()
        )
        binding = hashlib.sha256(
            (
                provider.fingerprint
                + operator.recovery_scope()
                + self.recovery_policy.model_dump_json()
                + provider.bound.model_dump_json()
            ).encode()
        ).hexdigest()
        state = self.store.configure(
            JobPolicy(max_steps=max_steps, max_commands=max_commands, binding=binding)
        )
        if state.phase in {"running", "working"}:
            self.store.update(
                phase="interrupted",
                reason="owner_restart_requires_reconciliation",
                recovery_required=True,
            )
        elif state.phase == "approval_required":
            self.store.update(
                phase="operator_required", reason="process_local_approval_handle_lost"
            )
        self._serial = asyncio.Lock()
        self._active: Execution | None = None
        self._task: asyncio.Task[None] | None = None
        self._prepared: PreparedStep | None = None
        self._requests: set[asyncio.Task[ProviderReply]] = set()
        self._view_epoch: int | None = None

    def _claim(
        self, kind: Literal["loop", "action", "observe", "reconcile"], epoch: int
    ) -> Execution:
        if (
            self._active is not None
            or self._serial.locked()
            or self.journal._operation_lock.locked()
        ):
            raise ControlError("another job operation is active")
        owner = Execution(kind, epoch, asyncio.current_task())
        self._active = owner
        return owner

    def _release(self, owner: Execution) -> None:
        if self._active is owner:
            self._active = None

    @contextmanager
    def _execution(
        self, kind: Literal["action", "observe", "reconcile"]
    ) -> Iterator[Execution]:
        owner = self._claim(kind, self.operator.ledger.state()[1])
        try:
            yield owner
        finally:
            self._release(owner)

    def _failed(self, owner: Execution) -> None:
        if self._active is not owner:
            return
        state = self.store.read()
        assert state is not None
        pending = (
            bool(self.journal.unresolved())
            or self.operator.ledger.state()[2] is not None
        )
        if (
            pending
            or state.recovery_required
            or owner.kind == "reconcile"
            or (owner.charged and state.phase not in {"paused", "cancelled"})
        ):
            self.store.require_recovery("owned_operation_requires_reconciliation")

    async def abandon(self, work: asyncio.Task[dict[str, object]]) -> None:
        # A rejected client never revokes a different execution owner.
        owner = self._active
        if owner is not None and owner.task is work:
            try:
                await self.pause()
            except ControlError:
                pass  # A stricter host stop is already in force; never resume it.
        work.cancel()

    @property
    def provider_pending(self) -> bool:
        return any(not t.done() for t in self._requests)

    def progress(self) -> ProgressContext:
        entries = self.journal.actions()
        return ProgressContext(
            actions_recorded=len(entries),
            recent=tuple(
                PublicStep(
                    operation=e.action.operation,
                    acknowledgement=e.acknowledgement.status
                    if e.acknowledgement
                    else "missing",
                )
                for e in entries[-4:]
            ),
        )

    async def _inference(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        mode: Literal["plan", "recover"],
        reservation: str,
    ) -> ProviderReply:
        if self.provider_pending:
            raise ControlError("a prior provider request is still owned")
        progress = self.progress()
        timeout = min(self.provider.timeout_seconds, self.journal.remaining_seconds())

        async def request() -> ProviderReply:
            try:
                reply = await self.provider.request(
                    task=task, observation=observation, progress=progress, mode=mode
                )
            except ProviderFailure as error:
                if error.usage is not None and self.provider.bound != Resources():
                    self.journal.settle_model(reservation, error.usage)
                raise
            if reply.usage is not None and self.provider.bound != Resources():
                self.journal.settle_model(reservation, reply.usage)
            elif reply.usage not in (None, Resources()):
                self.journal.settle_model(reservation, reply.usage)
                raise ProviderFailure("offline_provider_reported_usage")
            return reply

        pending = asyncio.create_task(request())
        self._requests.add(pending)

        def collected(done: asyncio.Task[ProviderReply]) -> None:
            self._requests.discard(done)
            if not done.cancelled():
                done.exception()

        pending.add_done_callback(collected)
        return await asyncio.wait_for(asyncio.shield(pending), timeout)

    async def _current(self, observation: Observation, epoch: int) -> None:
        self.operator.ledger.check_epoch(epoch)
        guard = getattr(self.backend, "_recovery_guard", None)
        timeout = self.journal.remaining_seconds()
        if (
            guard is None
            or await asyncio.wait_for(guard(observation), timeout) is not True
        ):
            raise ControlError("planning image/reference or native state changed")
        self.operator.ledger.check_epoch(epoch)

    def _model(self, action_id: str, epoch: int) -> Model:
        service = self

        class BoundModel:
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                reply = await service._inference(
                    task=task,
                    observation=observation,
                    mode="plan",
                    reservation=f"proposal:{action_id}",
                )
                decision = Decision.model_validate_json(
                    json.dumps(json_object(reply.text))
                )
                await service._current(observation, epoch)
                if decision.kind == "complete":
                    if service.provider.bound == Resources():
                        service.journal.settle_model(
                            f"proposal:{action_id}", Resources()
                        )
                    raise ModelComplete(epoch)
                assert decision.proposal is not None
                return decision.proposal

        return BoundModel()

    def _assessor(self) -> RecoveryAssessor:
        service = self

        class BoundAssessor:
            async def assess(
                self, *, task: AgentTask, observation: Observation
            ) -> RecoveryAssessment:
                state = service.journal.recovery.read()
                assert state is not None
                reply = await service._inference(
                    task=task,
                    observation=observation,
                    mode="recover",
                    reservation=f"recovery-assessment:{state.attempts}",
                )
                return RecoveryAssessment.model_validate_json(
                    json.dumps(json_object(reply.text))
                )

        return BoundAssessor()

    def _phase(self, phase: JobStatePhase, reason: str) -> None:
        self.store.update(phase=phase, reason=reason)

    def status(self) -> dict[str, object]:
        run, job = self.journal.state(), self.store.read()
        assert job is not None
        mode, _, marker = self.operator.ledger.state()
        return {
            "run_id": run.run_id,
            "task": run.task.model_dump(mode="json"),
            "phase": job.phase,
            "reason": job.reason,
            "steps": len(job.steps),
            "max_steps": job.policy.max_steps,
            "usage": run.usage.model_dump(mode="json"),
            "pending_actions": len(self.journal.unresolved()),
            "provider_pending": self.provider_pending,
            "completion_verified": False,
            "recovery_required": job.recovery_required,
            "active_operation": self._active.kind if self._active else None,
            "control_mode": mode,
            "input_quarantined": marker is not None,
        }

    async def _one(
        self, owner: Execution, command: Command | None = None
    ) -> dict[str, object]:
        if self._active is not owner or self._serial.locked():
            raise ControlError("operation does not own execution")
        owner.charged = False
        async with self._serial:
            try:
                if command is not None:
                    assert command.proposal is not None
                    view = self.journal._live_observation
                    if (
                        self._view_epoch != owner.epoch
                        or view is None
                        or command.observation_id != view.observation_id
                        or command.proposal.operation.kind
                        not in self.journal._read().task.allowed_actions
                    ):
                        raise ControlError(
                            "manual input requires a current permitted view/proposal"
                        )
                # Only short SQLite metadata is covered, never provider/native I/O.
                with self.operator.ledger.admitting(owner.epoch):
                    action_id = self.store.reserve_step()
                    owner.charged = True
                if command is None:
                    prepared = await self.executor.prepare_step(
                        model=self._model(action_id, owner.epoch),
                        action_id=action_id,
                        model_bound=self.provider.bound,
                        expected_epoch=owner.epoch,
                    )
                else:
                    assert (
                        command.proposal is not None
                        and command.observation_id is not None
                    )
                    prepared = await self.executor.prepare_action(
                        proposal=command.proposal,
                        action_id=action_id,
                        observation_id=command.observation_id,
                        expected_epoch=owner.epoch,
                    )
                try:
                    result = await prepared.continue_step()
                except ApprovalRequired:
                    self._prepared = prepared
                    self._phase(
                        "approval_required", "trusted_exact_action_approval_required"
                    )
                    raise
                self._view_epoch = None
                if result.acknowledgement.status == "uncertain":
                    self.store.require_recovery(
                        "uncertain_input_requires_reconciliation"
                    )
                return self._step_public(result)
            except (ModelComplete, ApprovalRequired):
                raise
            except BaseException as error:
                if owner.charged:
                    self._failed(owner)
                if isinstance(error, BudgetExceeded):
                    state = self.store.read()
                    if state is not None and state.phase not in {"paused", "cancelled"}:
                        self._phase("exhausted", "cumulative_budget_exhausted")
                raise

    @staticmethod
    def _step_public(result: StepResult) -> dict[str, object]:
        return {
            "action": result.action.model_dump(mode="json"),
            "acknowledgement": result.acknowledgement.model_dump(mode="json"),
            "after_observation_id": result.after.observation_id
            if result.after
            else None,
        }

    async def _loop(self, owner: Execution) -> None:
        try:
            while True:
                await self._one(owner)
                state = self.store.read()
                assert state is not None
                if state.phase in {
                    "paused",
                    "cancelled",
                    "operator_required",
                    "interrupted",
                }:
                    return
                self._phase("running", "step_recorded")
                await asyncio.sleep(0)
        except ModelComplete as done:
            state = self.store.read()
            if state is not None and state.phase not in {"paused", "cancelled"}:
                try:
                    self.operator.ledger.check_epoch(done.args[0])
                except ControlError:
                    self._phase(
                        "operator_required", "control_changed_before_completion"
                    )
                else:
                    self._phase("model_complete", "model_declared_complete_unverified")
        except ApprovalRequired:
            pass
        except asyncio.CancelledError:
            self._failed(owner)
            raise
        except ControlError:
            # A stop between admission and the first step is a recoverable gate.
            state = self.store.read()
            if not owner.charged and state is not None and state.phase == "running":
                self._phase("ready", "control_changed_before_step_admission")
        except BudgetExceeded:
            state = self.store.read()
            if state is not None and state.phase not in {"paused", "cancelled"}:
                self._phase("exhausted", "cumulative_budget_exhausted")
        except Exception:
            state = self.store.read()
            if state is not None and state.phase not in {"paused", "cancelled"}:
                self._phase("error", "planning_or_dispatch_failed_inspect_evidence")
        finally:
            self._release(owner)

    def _start(
        self, *, expected_epoch: int | None = None, resume_paused: bool = False
    ) -> None:
        if self.provider_pending:
            raise ControlError("provider work remains owned")
        state = self.store.read()
        assert state is not None
        if state.resume_epoch is not None:
            if expected_epoch is not None and expected_epoch != state.resume_epoch:
                raise ControlError(
                    "loop admission conflicts with retained resume epoch"
                )
            expected_epoch = state.resume_epoch
        paused_handoff = (
            resume_paused
            and expected_epoch is not None
            and state.phase == "paused"
            and state.pause_epoch is not None
            and state.pause_epoch + 1 == expected_epoch
        )
        if (state.phase != "ready" and not paused_handoff) or state.recovery_required:
            raise ControlError(
                "job is not ready; inspect status/resume or trusted review"
            )
        with self.operator.ledger.admitting(expected_epoch) as epoch:
            owner = self._claim("loop", epoch)
            try:
                self._phase("running", "run_requested")
            except BaseException:
                self._release(owner)
                raise
        self._task = asyncio.create_task(self._loop(owner))
        owner.task = self._task

        def finished(done: asyncio.Task[None]) -> None:
            # Cancellation before the first coroutine slice still releases its
            # synchronous admission. A stale callback cannot release a new owner.
            self._release(owner)
            if not done.cancelled():
                done.exception()

        self._task.add_done_callback(finished)

    async def pause(self) -> dict[str, object]:
        state = self.store.read()
        assert state is not None
        if state.phase == "paused":
            return self.status()
        owner = self._active
        if state.phase not in {"ready", "running", "working"} and not (
            owner is not None
            and owner.kind == "reconcile"
            and state.phase == "interrupted"
        ):
            raise ControlError("generic pause cannot replace an operator/terminal gate")
        _, before_epoch, marker = self.operator.ledger.state()
        run = self.journal._read()
        scope = None
        try:
            action, _, claim_epoch = (
                self.operator.ledger.pause_intent(marker)
                if marker
                else (None, "", None)
            )
            scope = AgentPauseBinding(
                run_id=run.run_id,
                target_id=run.target_id,
                journal=str(self.journal.path),
                binding=state.policy.binding,
                marker=marker,
                action=action,
                claim_epoch=claim_epoch,
            )
        except (ControlError, ValueError):
            pass  # Stop remains possible; unattributable pauses cannot grant resume.
        token = uuid4().hex
        epoch = self.operator.ledger.agent_pause(
            token,
            epoch=before_epoch if state.resume_epoch is None else state.resume_epoch,
            scope=scope,
        )
        self.journal._live_observation = None
        self._view_epoch = None
        self.store.update(
            phase="paused",
            reason="agent_pause",
            pause_epoch=epoch,
            pause_token=token,
            pause_scope=scope,
            recovery_required=state.recovery_required
            or marker is not None
            or (owner is not None and owner.kind == "reconcile"),
        )
        if (
            owner is not None
            and owner.task is not None
            and owner.task is not asyncio.current_task()
        ):
            owner.task.cancel()
        return self.status()

    def _check_pause_binding(self, scope: AgentPauseBinding) -> None:
        run, job = self.journal.state(), self.store.read()
        assert job is not None
        if (scope.run_id, scope.target_id, scope.journal, scope.binding) != (
            run.run_id,
            run.target_id,
            str(self.journal.path),
            job.policy.binding,
        ):
            raise ControlError("pause provenance belongs to another job")
        if scope.action is not None:
            if (scope.action.run_id, scope.action.target_id) != (
                run.run_id,
                run.target_id,
            ):
                raise ControlError("pause intent belongs to another job")
            if any(
                entry.action.action_id == scope.action.action_id
                and entry.action != scope.action
                for entry in self.journal.actions()
            ):
                raise ControlError("pause conflicts with immutable journal intent")

    async def resume(self) -> dict[str, object]:
        if self.provider_pending:
            raise ControlError("prior provider work has not settled")
        with self._execution("reconcile") as owner:
            state = self.store.read()
            assert state is not None
            recovering = state.phase == "interrupted" or state.recovery_required
            if state.resume_epoch is not None:
                owner.epoch = state.resume_epoch
            if state.phase == "paused":
                if (
                    state.pause_scope is None
                    or state.pause_epoch is None
                    or state.pause_token is None
                ):
                    raise ControlError(
                        "pause lacks bound provenance; trusted intervention required"
                    )
                self._check_pause_binding(state.pause_scope)
                marker = self.operator.ledger.state()[2]
                recovering = (
                    recovering or marker is not None or bool(self.journal.unresolved())
                )
                if recovering:
                    self.journal.remaining_seconds()
                else:
                    self.journal.ready()
                owner.epoch = self.operator.ledger.resume_agent_pause(
                    token=state.pause_token,
                    epoch=state.pause_epoch,
                    scope=state.pause_scope,
                    marker=marker,
                )
                if recovering:
                    with self.operator.ledger.controlled(owner.epoch):
                        self.store.update(
                            phase="interrupted",
                            reason="own_pause_entered_recovery",
                            recovery_required=True,
                            resume_epoch=owner.epoch,
                        )
            elif state.phase != "interrupted" and not (
                state.phase == "ready" and state.resume_epoch is not None
            ):
                raise ControlError("generic resume cannot clear this gate")
            if recovering:
                with self.operator.ledger.controlled(owner.epoch):
                    self.store.update(
                        phase="interrupted",
                        reason="bounded_reconciliation_requested",
                        recovery_required=True,
                        resume_epoch=owner.epoch,
                    )
                try:
                    result = await self.executor.reconcile(
                        assessor=self._assessor(),
                        policy=self.recovery_policy,
                        model_bound=self.provider.bound,
                        expected_epoch=owner.epoch,
                    )
                    current = self.store.read()
                    if current is not None and current.phase in {"paused", "cancelled"}:
                        return self.status()
                    if result.disposition in {"operator_required", "exhausted"}:
                        self._phase(result.disposition, result.reason)
                        return self.status()
                    with self.operator.ledger.admitting(owner.epoch):
                        self.store.update(
                            phase="model_complete"
                            if result.disposition == "observed_completion"
                            else "ready",
                            reason="recovery_model_postcondition_unverified"
                            if result.disposition == "observed_completion"
                            else "fresh_reconciliation_complete",
                            recovery_required=False,
                            resume_epoch=None
                            if result.disposition == "observed_completion"
                            else owner.epoch,
                        )
                    if result.disposition == "observed_completion":
                        return self.status()
                except BaseException:
                    self._failed(owner)
                    raise
            self._release(owner)
            self._start(
                expected_epoch=owner.epoch,
                resume_paused=state.phase == "paused" and not recovering,
            )
            return self.status()

    async def cancel(self) -> dict[str, object]:
        state = self.store.read()
        if (
            state is not None
            and state.phase == "cancelled"
            and self.operator.ledger.state()[0] == "cancelled"
        ):
            return self.status()
        self.operator.cancel()
        self.journal._live_observation = None
        self._view_epoch = None
        self._phase("cancelled", "agent_cancelled")
        if self._prepared is not None and (
            self._active is None or self._active.kind != "action"
        ):
            self._prepared.close()
            self._prepared = None
        if self._active is not None and self._active.task is not None:
            self._active.task.cancel()
        return self.status()

    async def host_approve(self, action_id: str) -> dict[str, object]:
        """Trusted embedding only, with the same execution/stop ownership."""
        prepared = self._prepared
        if prepared is None or prepared.action.action_id != action_id:
            raise ControlError("no matching live prepared action")
        with self._execution("action") as owner:
            self.operator.ledger.check_epoch(owner.epoch)
            owner.charged = True  # Original preparation already paid this step.
            self._phase("working", "trusted_prepared_continuation")
            try:
                self.operator.approve(
                    prepared.action, geometry=prepared.before.geometry
                )
                result = await prepared.continue_step()
                if result.acknowledgement.status == "uncertain":
                    self.store.require_recovery("trusted_continuation_uncertain")
                else:
                    state = self.store.read()
                    if state is not None and state.phase not in {"paused", "cancelled"}:
                        self._phase("ready", "trusted_prepared_continuation_recorded")
                return self._step_public(result)
            except BaseException:
                self._failed(owner)
                raise
            finally:
                self._prepared = None

    async def command(self, command: Command) -> dict[str, object]:
        command = Command.model_validate(command)
        self.store.validate()
        if command.method == "status":
            return self.status()
        try:
            previous = self.store.reserve_command(
                command.request_id, command.method, command.model_dump_json()
            )
        except BudgetExceeded:
            # Stop remains available after command admission is exhausted. It
            # records control/phase evidence without another command/result row.
            if command.method == "pause":
                return await self.pause()
            if command.method == "cancel":
                return await self.cancel()
            raise
        if previous is not None:
            return json_object(previous)
        try:
            if command.method == "run":
                self._start()
                result = self.status()
            elif command.method == "pause":
                result = await self.pause()
            elif command.method == "cancel":
                result = await self.cancel()
            elif command.method == "resume":
                result = await self.resume()
            elif command.method == "observe":
                with self._execution("observe") as owner:
                    epoch = owner.epoch
                    frame = await self.executor.observe()
                    if self.operator.ledger.state()[1] != epoch:
                        raise ControlError("control changed while observing")
                    self._view_epoch = epoch
                    result = frame.model_dump(mode="json")
                self.store.finish_command(
                    command.request_id,
                    '{"code":"observation_consumed","reason":"request a new view; old response is not replayed"}',
                )
                return result
            else:
                state = self.store.read()
                assert state is not None
                if state.phase != "ready" or state.resume_epoch is not None:
                    raise ControlError(
                        "manual input requires a ready job without a pending resume handoff"
                    )
                with self._execution("action") as owner:
                    result = await self._one(owner, command)
                    current = self.store.read()
                    if current is not None and current.phase == "working":
                        self._phase("ready", "manual_action_recorded")
        except asyncio.CancelledError:
            raise  # The owning operation records its gate; rejected clients do not.
        except Exception as error:
            if isinstance(error, ApprovalRequired):
                result = {"code": "approval_required"}
            elif isinstance(error, BudgetExceeded):
                result = {"code": "budget_exhausted"}
            else:
                result = {"code": "request_denied", "reason": type(error).__name__}
        self.store.finish_command(
            command.request_id, json.dumps(result, separators=(",", ":"))
        )
        return result

    async def close(self) -> None:
        owner = self._active
        if (
            owner is not None
            and owner.task is not None
            and owner.task is not asyncio.current_task()
        ):
            try:
                await self.pause()
            except ControlError:
                pass
            owner.task.cancel()
            await asyncio.gather(owner.task, return_exceptions=True)
        if self._prepared is not None:
            self._prepared.close()
            self._prepared = None
        if self._requests:
            _, pending = await asyncio.wait(self._requests, timeout=5.0)
            if pending:
                raise ControlError(
                    "provider requests still owned; retain owner until settlement"
                )
        try:
            idle = await asyncio.wait_for(input_idle(self.backend), timeout=1.0)
        except Exception as error:
            raise ControlError(
                "native settlement unavailable; retain host/journal for retry"
            ) from error
        if not idle:
            raise ControlError(
                "native work remains owned; retain host/journal until settlement"
            )
