"""Journaled one-step execution; reconciliation and native ownership stay separate."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from collider_kvm.agent import Model
from collider_kvm.agent.recovery import RecoveryAssessor
from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionProposal,
    Backend,
    ContractViolation,
    Observation,
)
from collider_kvm.control import ControlError, OperatorContext, input_idle
from collider_kvm.journal import Journal
from collider_kvm.journal.models import JournalError, OwnershipError, Resources
from collider_kvm.journal.recovery import RecoveryPolicy
from collider_kvm.runtime import (
    ObservationError,
    PreparedStep,
    StepResult,
    _send_once,
    _uncertain,
)
from collider_kvm.runtime.recovery import RecoveryController, RecoveryResult


class DispatchPersistenceError(JournalError):
    def __init__(self, action: Action, acknowledgement: Acknowledgement) -> None:
        self.action = action
        self.acknowledgement = acknowledgement
        super().__init__(
            "dispatch evidence could not commit; journal intent remains unresolved"
        )


class DurableExecutor:
    """A local owner executes one bounded step; never replays pending intent.

    Pass only the public task/image to a model. Resource bounds are trusted caller
    configuration, not model declarations. Zero resources explicitly designate an
    offline policy; provider usage must be settled by a trusted adapter later.
    """

    def __init__(
        self,
        journal: Journal,
        backend: Backend,
        *,
        operator: OperatorContext | None = None,
    ) -> None:
        journal._owner.check()
        self._journal = journal
        self._backend = backend
        self._operator = operator

    @asynccontextmanager
    async def _owned(self) -> AsyncIterator[None]:
        self._journal._owner.check()
        lock = self._journal._operation_lock
        if lock.locked():
            raise OwnershipError("another operation is active for this executor")
        async with lock:
            yield

    async def _observe(self) -> Observation:
        self._journal._live_observation = None
        timeout = self._journal.remaining_seconds()
        frame = Observation.model_validate(
            await asyncio.wait_for(self._backend.observe(), timeout=timeout)
        )
        self._journal.record_observation(frame)
        self._journal._live_observation = frame
        return frame

    async def observe(self) -> Observation:
        """Record a new public image; historical artifacts never become live refs."""
        async with self._owned():
            return await self._observe()

    async def reconcile(
        self,
        *,
        assessor: RecoveryAssessor,
        policy: RecoveryPolicy,
        model_bound: Resources,
        expected_epoch: int | None = None,
    ) -> RecoveryResult:
        return await RecoveryController(self).reconcile(
            assessor=assessor,
            policy=policy,
            model_bound=model_bound,
            expected_epoch=expected_epoch,
        )

    async def recover_and_continue(
        self,
        *,
        assessor: RecoveryAssessor,
        policy: RecoveryPolicy,
        model_bound: Resources,
        retry_model: Model,
        retry_bound: Resources,
    ) -> RecoveryResult:
        return await RecoveryController(self).recover_and_continue(
            assessor=assessor,
            policy=policy,
            model_bound=model_bound,
            retry_model=retry_model,
            retry_bound=retry_bound,
        )

    async def step(
        self, *, model: Model, action_id: str, model_bound: Resources
    ) -> StepResult:
        prepared = await self.prepare_step(
            model=model, action_id=action_id, model_bound=model_bound
        )
        return await prepared.continue_step()

    async def prepare_step(
        self,
        *,
        model: Model,
        action_id: str,
        model_bound: Resources,
        expected_epoch: int | None = None,
    ) -> PreparedStep:
        return await self._prepare_handle(
            model=model,
            action_id=action_id,
            model_bound=model_bound,
            expected_epoch=expected_epoch,
        )

    async def prepare_action(
        self,
        *,
        proposal: ActionProposal,
        action_id: str,
        observation_id: str,
        expected_epoch: int | None = None,
    ) -> PreparedStep:
        """Constrained manual input from this owner's live view, same dispatch gate."""

        class FixedModel:
            async def propose(
                self, *, task: object, observation: Observation
            ) -> ActionProposal:
                return ActionProposal.model_validate(proposal)

        return await self._prepare_handle(
            model=FixedModel(),
            action_id=action_id,
            model_bound=Resources(),
            observation_id=observation_id,
            expected_epoch=expected_epoch,
        )

    async def _prepare_handle(
        self,
        *,
        model: Model,
        action_id: str,
        model_bound: Resources,
        observation_id: str | None = None,
        expected_epoch: int | None = None,
    ) -> PreparedStep:
        operator = self._operator
        if operator is None or operator.target_id != self._journal.state().target_id:
            raise ControlError(
                "a trusted host operator context for this target is required"
            )
        async with operator.watching(expected_epoch=expected_epoch) as epoch:
            if observation_id is None:
                before, action = await self._prepare(
                    model=model, action_id=action_id, model_bound=model_bound
                )
            else:
                before, action = await self._prepare(
                    model=model,
                    action_id=action_id,
                    model_bound=model_bound,
                    observation_id=observation_id,
                )
            operator.ledger.check_epoch(epoch)
        return PreparedStep(
            before=before,
            action=action,
            epoch=epoch,
            operator=operator,
            dispatch=lambda: self._dispatch(
                before=before, action=action, operator=operator, epoch=epoch
            ),
            check_owner=self._journal._owner.check,
            release=lambda: None,
        )

    async def _prepare(
        self,
        *,
        model: Model,
        action_id: str,
        model_bound: Resources,
        observation_id: str | None = None,
    ) -> tuple[Observation, Action]:
        async with self._owned():
            if not isinstance(action_id, str) or not action_id:
                raise ValueError("action ID must be nonempty")
            if action_id in self._journal.recovery.reserved_action_ids():
                raise JournalError("action ID already exists; IDs are single-use")
            state = self._journal.ready()
            self._journal.recovery.reserve_continuation(action_id)
            if observation_id is None:
                before = await self._observe()
            else:
                live = self._journal._live_observation
                if live is None or live.observation_id != observation_id:
                    raise ControlError(
                        "manual input requires this owner's current live observation"
                    )
                before = live
            reservation_id = f"proposal:{action_id}"
            bound = Resources.model_validate(model_bound)
            self._journal.reserve_model(reservation_id, bound)
            timeout = self._journal.remaining_seconds()
            proposal = ActionProposal.model_validate(
                await asyncio.wait_for(
                    model.propose(task=state.task, observation=before),
                    timeout=timeout,
                )
            )
            if bound == Resources():
                self._journal.settle_model(reservation_id, Resources())
            if proposal.operation.kind not in state.task.allowed_actions:
                raise ContractViolation(
                    "invalid_action", "operation is not allowed by this task"
                )
            action = Action(
                run_id=state.run_id,
                action_id=action_id,
                target_id=before.target_id,
                observation_id=before.observation_id,
                connection_generation=before.connection_generation,
                operation=proposal.operation,
                risk=proposal.risk,
                timeout_seconds=proposal.timeout_seconds,
                expected_postcondition=proposal.expected_postcondition,
            )
            return before, action

    async def _dispatch(
        self,
        *,
        before: Observation,
        action: Action,
        operator: OperatorContext,
        epoch: int,
    ) -> StepResult:
        async with self._owned():
            self._journal.preflight_action(action)
            self._journal._live_observation = None
            token = operator.ledger.claim(
                action, epoch=epoch, provenance=str(self._journal.path)
            )
            self._journal.begin_action(action)
            try:
                ack = await _send_once(
                    self._backend,
                    action,
                    timeout_seconds=self._journal.remaining_seconds(),
                )
            except BaseException as error:
                ack = _uncertain(
                    action,
                    code="transport_error",
                    message="dispatch interrupted; do not replay automatically",
                )
                try:
                    self._journal.record_acknowledgement(ack)
                except Exception as persistence_error:
                    error.add_note(
                        f"uncertainty commit failed: {type(persistence_error).__name__}"
                    )
                raise
            try:
                self._journal.record_acknowledgement(ack)
            except Exception as error:
                raise DispatchPersistenceError(action, ack) from error
            operator.ledger.finish(
                token,
                evidence=ack.model_dump_json(),
                known=ack.status != "uncertain",
                idle=await input_idle(self._backend),
            )
            after = None
            if ack.status in {"accepted", "applied"}:
                try:
                    after = await self._observe()
                    self._journal.record_after(action.action_id, after)
                except BaseException as error:
                    try:
                        self._journal.record_after(
                            action.action_id, None, error_kind=type(error).__name__
                        )
                    except Exception as persistence_error:
                        error.add_note(
                            f"follow-up failure commit failed: {type(persistence_error).__name__}"
                        )
                    if not isinstance(error, Exception):
                        raise
                    raise ObservationError(
                        before=before, action=action, acknowledgement=ack
                    ) from error
            return StepResult(
                before=before, action=action, acknowledgement=ack, after=after
            )
