"""Bounded, image-driven reconciliation under the original durable owner.

No device rollback or ACK rewriting. Host policy, native settlement and public
image assessment are separate gates; an assessment is never operator authority.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from collider_kvm.agent import Model
from collider_kvm.agent.recovery import RecoveryAssessment, RecoveryAssessor
from collider_kvm.contracts import Action, BackendStatus, Observation
from collider_kvm.control import ControlError
from collider_kvm.journal.models import BudgetExceeded, Resources, ResumeError
from collider_kvm.journal.recovery import RecoveryPolicy, Resolution
from collider_kvm.runtime import StepResult

if TYPE_CHECKING:
    from collider_kvm.runtime.durable import DurableExecutor


@dataclass(frozen=True)
class RecoveryResult:
    disposition: Literal[
        "ready", "observed_completion", "safe_retry", "operator_required", "exhausted"
    ]
    reason: str
    observation: Observation | None = None
    assessment: RecoveryAssessment | None = None
    resolution: Resolution | None = None
    review: RecoveryReview | None = None
    retry: StepResult | None = None


class RecoveryReview:
    """Live trusted-host confirmation, bound to exactly the inspected image."""

    def __init__(
        self,
        controller: RecoveryController,
        action: Action,
        marker: str,
        frame: Observation,
        assessment: RecoveryAssessment,
        epoch: int,
    ) -> None:
        self._controller, self.action, self.marker = controller, action, marker
        self.observation, self.assessment, self._epoch = frame, assessment, epoch
        state = controller.store.read()
        assert state is not None
        self._revision = state.revision
        self._used = False

    async def confirm(
        self, *, disposition: Literal["observed_completion", "safe_retry"], reason: str
    ) -> RecoveryResult:
        if self._used or not reason.strip():
            raise ControlError("review is consumed or lacks an operator reason")
        self._used = True
        controller = self._controller
        async with controller.executor._owned():
            state = controller.store.read()
            if (
                state is None
                or state.revision != self._revision
                or state.phase != "operator_required"
            ):
                raise ControlError(
                    "recovery review changed; inspect a new current image"
                )
            async with controller.operator.watching(
                expected_epoch=self._epoch, recovery_marker=self.marker
            ):
                return await controller._settle(
                    self.action,
                    self.marker,
                    self.observation,
                    self.assessment,
                    self._epoch,
                    disposition,
                    "operator",
                    reason,
                )


class RecoveryController:
    def __init__(self, executor: DurableExecutor) -> None:
        if executor._operator is None:
            raise ControlError("recovery requires a trusted host operator context")
        self.executor, self.journal = executor, executor._journal
        self.backend, self.operator = executor._backend, executor._operator
        self.store = self.journal.recovery

    async def _bounded[T](self, factory: Callable[[], Awaitable[T]]) -> T:
        state = self.store.read()
        assert state is not None
        timeout = min(
            state.policy.attempt_timeout_seconds, self.journal.remaining_seconds()
        )
        return await asyncio.wait_for(factory(), timeout=timeout)

    async def _guard(self, frame: Observation) -> bool:
        check = getattr(self.backend, "_recovery_guard", None)
        return check is not None and await self._bounded(lambda: check(frame)) is True

    def _check_control(self, epoch: int, marker: str | None) -> None:
        if self.operator.ledger.state() != ("running", epoch, marker):
            raise ControlError("operator control/epoch/marker changed during recovery")

    @staticmethod
    def _fresh(
        frame: Observation,
        *,
        since: datetime,
        max_age: float,
        seen: tuple[str, ...] = (),
    ) -> str | None:
        capture = frame.capture
        now = datetime.now(UTC)
        if capture.provenance == "cache" or capture.liveness == "stale":
            return "stale_video"
        if (
            capture.liveness != "verified"
            or capture.clock != "host"
            or capture.captured_at is None
        ):
            return "freshness_unverified"
        if capture.source_frame_id is None or capture.source_frame_id in seen:
            return "source_frame_reused"
        if not since <= capture.captured_at <= frame.received_at <= now:
            return "frame_not_current"
        if (now - capture.captured_at).total_seconds() > max_age:
            return "frame_too_old"
        return None

    def _pause(
        self,
        reason: str,
        *,
        exhausted: bool = False,
        frame: Observation | None = None,
        assessment: RecoveryAssessment | None = None,
        action: Action | None = None,
        marker: str | None = None,
        epoch: int = 0,
    ) -> RecoveryResult:
        self.store.update(
            "recovery_paused",
            phase="exhausted" if exhausted else "operator_required",
            reason=reason[:2048],
        )
        review = (
            RecoveryReview(self, action, marker, frame, assessment, epoch)
            if (
                not exhausted
                and action is not None
                and marker is not None
                and frame is not None
                and assessment is not None
            )
            else None
        )
        return RecoveryResult(
            "exhausted" if exhausted else "operator_required",
            reason,
            frame,
            assessment,
            review=review,
        )

    async def reconcile(
        self,
        *,
        assessor: RecoveryAssessor,
        policy: RecoveryPolicy,
        model_bound: Resources,
        expected_epoch: int | None = None,
    ) -> RecoveryResult:
        async with self.executor._owned():
            run = self.journal.state()
            if self.operator.target_id != run.target_id:
                raise ResumeError("recovery context belongs to another target")
            with self.operator.ledger.controlled(expected_epoch) as (epoch, marker):
                pass  # Capture admitted authority before configuring/repairing recovery.
            self.store.validate_proofs()
            state = self.store.configure(policy, self.operator.recovery_scope())
            self._check_control(epoch, marker)
            if state.phase == "exhausted":
                return RecoveryResult("exhausted", state.reason)
            # A killed settlement is never presumed committed. Reconcile the
            # exact two-store proof, or retain the gate and get fresh evidence.
            if state.phase == "settling":
                assert state.decision_id is not None
                decision = self.store.resolution(state.decision_id)
                matched = self.operator.ledger.reconciliation_matches(
                    resolution_id=decision.resolution_id,
                    digest=decision.digest(),
                    token=decision.marker,
                )
                if marker is None and matched:
                    self.store.activate(decision)
                elif marker == decision.marker and not matched:
                    self.store.update(
                        "recovery_interrupted_settlement",
                        phase="ready",
                        reason="fresh_evidence_required_after_interrupted_settlement",
                    )
                else:
                    raise ResumeError(
                        "unresolved/conflicting cross-store reconciliation transition"
                    )
            action: Action | None = None
            if marker is not None:
                action, provenance = self.operator.ledger.command(marker)
                if (action.run_id, action.target_id, provenance) != (
                    run.run_id,
                    run.target_id,
                    str(self.journal.path),
                ):
                    raise ResumeError("target command belongs to another run/database")
                entries = self.journal.actions()
                existing = next(
                    (
                        entry
                        for entry in entries
                        if entry.action.action_id == action.action_id
                    ),
                    None,
                )
                if existing is not None and existing.action != action:
                    raise ResumeError(
                        "target command conflicts with immutable journal intent"
                    )
                if any(
                    entry.action.action_id != action.action_id
                    for entry in self.journal.unresolved()
                ):
                    raise ResumeError("journal has another unresolved input")
            elif self.journal.unresolved():
                return self._pause(
                    "missing_target_marker_requires_operator_reconciliation"
                )
            async with self.operator.watching(
                expected_epoch=epoch, recovery_marker=marker
            ):
                return await self._attempts(
                    action, marker, epoch, assessor, model_bound
                )

    async def _attempts(
        self,
        action: Action | None,
        marker: str | None,
        epoch: int,
        assessor: RecoveryAssessor,
        model_bound: Resources,
    ) -> RecoveryResult:
        while True:
            state = self.store.read()
            assert state is not None
            try:
                remaining = self.journal.remaining_seconds()
                if state.attempts >= state.policy.max_attempts:
                    return self._pause(
                        state.reason
                        if state.reason.startswith("attempt_budget_exhausted")
                        else f"attempt_budget_exhausted:{state.reason}",
                        exhausted=True,
                    )
                delay = max(0.0, state.next_attempt_wall - self.journal._now())
                if delay:
                    try:
                        await asyncio.wait_for(
                            asyncio.sleep(delay),
                            timeout=min(
                                remaining, state.policy.max_backoff_seconds + 1
                            ),
                        )
                    except TimeoutError:
                        return self._pause("backoff_wait_timed_out", exhausted=True)
                state = self.store.begin_attempt(marker)
                previous = BackendStatus.model_validate(
                    await self._bounded(self.backend.status)
                )
                if previous.target_id != self.journal._read().target_id:
                    raise ResumeError("reconnect target identity changed")
                reconnect = getattr(self.backend, "_reconnect", None)
                if reconnect is None:
                    return self._pause("adapter_has_no_reconnect_contract")
                await self._bounded(
                    partial(reconnect, refresh_auth=state.policy.refresh_auth)
                )
                status = BackendStatus.model_validate(
                    await self._bounded(self.backend.status)
                )
                if status.target_id != previous.target_id or not status.connected:
                    raise ResumeError(
                        "reconnected target identity/availability is invalid"
                    )
                if status.connection_generation <= max(
                    previous.connection_generation,
                    action.connection_generation if action else 0,
                ):
                    raise ResumeError("reconnect did not advance connection generation")
                since = datetime.now(UTC)
                frame = Observation.model_validate(
                    await self._bounded(self.backend.observe)
                )
                after = BackendStatus.model_validate(
                    await self._bounded(self.backend.status)
                )
                if (frame.target_id, frame.connection_generation, frame.geometry) != (
                    after.target_id,
                    after.connection_generation,
                    after.geometry,
                ) or (
                    not after.connected
                    or after.target_id != status.target_id
                    or after.connection_generation != status.connection_generation
                ):
                    raise ResumeError(
                        "recovery observation identity/generation/geometry changed"
                    )
                freshness = self._fresh(
                    frame,
                    since=since,
                    max_age=state.policy.max_frame_age_seconds,
                    seen=state.seen_frames,
                )
                self.journal.record_observation(frame)
                if freshness is not None:
                    self.store.update(
                        "recovery_observation_rejected", phase="ready", reason=freshness
                    )
                    continue
                if not await self._guard(frame):
                    self.store.update(
                        "recovery_native_unsettled",
                        phase="ready",
                        reason="native_or_reference_unsettled",
                    )
                    continue
                self.store.update(
                    "recovery_frame",
                    seen_frames=(*state.seen_frames, frame.capture.source_frame_id),
                )
                reservation = f"recovery-assessment:{state.attempts}"
                bound = Resources.model_validate(model_bound)
                self.journal.reserve_model(reservation, bound)
                assessment = RecoveryAssessment.model_validate(
                    await self._bounded(
                        partial(
                            assessor.assess,
                            task=self.journal._read().task,
                            observation=frame,
                        )
                    )
                )
                if bound == Resources():
                    self.journal.settle_model(reservation, Resources())
                self.store.validate_proofs()
                self._check_control(epoch, marker)
                current_guard = await self._guard(frame)
                self._check_control(epoch, marker)
                if (
                    not current_guard
                    or self._fresh(
                        frame, since=since, max_age=state.policy.max_frame_age_seconds
                    )
                    is not None
                ):
                    self.store.update(
                        "recovery_assessment_obsolete",
                        phase="ready",
                        reason="post_assessment_evidence_not_current",
                    )
                    continue
                current = self.store.read()
                assert current is not None
                stalls = (
                    current.stalls + 1
                    if current.last_progress == assessment.progress_key
                    else 0
                )
                self.store.update(
                    "recovery_assessment",
                    last_progress=assessment.progress_key,
                    stalls=stalls,
                )
            except BudgetExceeded:
                return self._pause("run_budget_exhausted", exhausted=True)
            except ResumeError:
                raise
            except ControlError:
                self.store.update(
                    "recovery_control_changed",
                    phase="operator_required",
                    reason="control_epoch_changed_after_assessment",
                )
                raise
            except asyncio.CancelledError:
                # Attempt/reservation remain charged and native work stays owned.
                raise
            except ValidationError:
                return self._pause("invalid_recovery_assessment_or_contract")
            except Exception as error:
                self.store.update(
                    "recovery_read_failed",
                    phase="ready",
                    reason=f"observation_or_transport_unavailable:{type(error).__name__}",
                )
                continue
            if action is None or marker is None:
                owed = self.store.refresh_continuation(
                    satisfied=assessment.postcondition == "satisfied"
                )
                prior = self.store.resolution(owed.resolution_id) if owed else None
                if owed is not None and assessment.postcondition == "unknown":
                    return self._pause(
                        "continuation_postcondition_unknown",
                        frame=frame,
                        assessment=assessment,
                    )
                self.store.update(
                    "recovery_current",
                    phase="complete",
                    reason="fresh_observation_no_unresolved_command",
                )
                if assessment.postcondition == "satisfied":
                    return RecoveryResult(
                        "observed_completion",
                        "current_image_postcondition_satisfied",
                        frame,
                        assessment,
                        prior,
                    )
                if (
                    assessment.postcondition == "not_satisfied"
                    and prior is not None
                    and owed is not None
                ):
                    return RecoveryResult(
                        "safe_retry",
                        "fresh_image_requires_new_plan_after_committed_resolution",
                        frame,
                        assessment,
                        prior,
                    )
                return RecoveryResult(
                    "ready",
                    "fresh_observation_no_unresolved_command",
                    frame,
                    assessment,
                )
            if not self.operator.permits_automatic_recovery(action):
                return self._pause(
                    "consequential_or_unclassified_phase_requires_operator",
                    frame=frame,
                    assessment=assessment,
                    action=action,
                    marker=marker,
                    epoch=epoch,
                )
            if (
                assessment.postcondition == "satisfied"
                and state.policy.allow_observed_completion
            ):
                return await self._settle(
                    action,
                    marker,
                    frame,
                    assessment,
                    epoch,
                    "observed_completion",
                    "host_policy",
                    assessment.reason,
                )
            if (
                assessment.postcondition == "not_satisfied"
                and action.operation.model_dump_json()
                in {op.model_dump_json() for op in state.policy.repeatable_operations}
            ):
                return await self._settle(
                    action,
                    marker,
                    frame,
                    assessment,
                    epoch,
                    "safe_retry",
                    "host_policy",
                    assessment.reason,
                )
            if (
                assessment.postcondition != "unknown"
                or stalls >= state.policy.max_stalls
            ):
                return self._pause(
                    "progress_stalled"
                    if assessment.postcondition == "unknown"
                    else "outcome_requires_operator",
                    frame=frame,
                    assessment=assessment,
                    action=action,
                    marker=marker,
                    epoch=epoch,
                )
            self.store.update(
                "recovery_waiting",
                phase="ready",
                reason="observation_did_not_resolve_outcome",
            )

    async def _settle(
        self,
        action: Action,
        marker: str,
        frame: Observation,
        assessment: RecoveryAssessment,
        epoch: int,
        kind: Literal["observed_completion", "safe_retry"],
        authority: Literal["host_policy", "operator"],
        reason: str,
    ) -> RecoveryResult:
        state = self.store.read()
        assert state is not None
        if self._fresh(
            frame,
            since=frame.capture.captured_at or frame.received_at,
            max_age=state.policy.max_frame_age_seconds,
        ) is not None or not await self._guard(frame):
            return self._pause("settlement_requires_current_settled_image")
        resolution = self.store.decision(
            action=action,
            marker=marker,
            frame=frame,
            kind=kind,
            authority=authority,
            scope=self.operator.recovery_scope(),
            epoch=epoch,
            reason=reason,
            assessment=assessment,
            expected_revision=state.revision,
        )
        if not await self._guard(frame):
            raise ControlError(
                "native/reference state changed after decision commit; settlement remains gated"
            )
        if (
            self._fresh(
                frame,
                since=frame.capture.captured_at or frame.received_at,
                max_age=state.policy.max_frame_age_seconds,
            )
            is not None
        ):
            raise ControlError(
                "image expired after decision commit; settlement remains gated"
            )
        self.operator.ledger.commit_reconciliation(
            token=marker,
            action=action,
            provenance=str(self.journal.path),
            resolution_id=resolution.resolution_id,
            digest=resolution.digest(),
            epoch=epoch,
        )
        self.store.activate(resolution)
        return RecoveryResult(kind, reason, frame, assessment, resolution)

    async def recover_and_continue(
        self,
        *,
        assessor: RecoveryAssessor,
        policy: RecoveryPolicy,
        model_bound: Resources,
        retry_model: Model,
        retry_bound: Resources,
    ) -> RecoveryResult:
        result = await self.reconcile(
            assessor=assessor, policy=policy, model_bound=model_bound
        )
        if result.disposition != "safe_retry":
            return result
        state = self.store.read()
        assert state is not None
        try:
            retry = await self.executor.step(
                model=retry_model,
                action_id=f"recovery-retry:{state.retries + 1}",
                model_bound=retry_bound,
            )
        except BudgetExceeded as error:
            async with self.executor._owned():
                return self._pause(
                    f"continuation_budget_exhausted:{error}", exhausted=True
                )
        return replace(result, retry=retry)
