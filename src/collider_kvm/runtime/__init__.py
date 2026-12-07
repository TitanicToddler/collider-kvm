"""One-step dispatch evidence; durable composition lives in runtime.durable."""

import asyncio
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Self

from pydantic import ValidationError

from collider_kvm.agent import Model
from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionError,
    ActionProposal,
    AgentTask,
    Backend,
    BackendStatus,
    ContractViolation,
    Observation,
)
from collider_kvm.control import (
    ApprovalRequired,
    ControlError,
    OperatorContext,
    input_idle,
)
from collider_kvm.journal.ownership import LocalOwner


@dataclass(frozen=True)
class StepResult:
    before: Observation
    action: Action
    acknowledgement: Acknowledgement
    after: Observation | None


class PreparedStep:
    """Host-only, process-local continuation of one inspected action/frame.

    No model/provider is called by continuation. Ephemeral preparations retain
    their lease until continued or explicitly closed. Durable preparations require
    their original journal owner to remain open; they are not crash recovery.
    """

    def __init__(
        self,
        *,
        before: Observation,
        action: Action,
        epoch: int,
        operator: OperatorContext,
        dispatch: Callable[[], Awaitable[StepResult]],
        check_owner: Callable[[], None],
        release: Callable[[], None],
    ) -> None:
        self._before, self._action, self._epoch = before, action, epoch
        self._operator, self._dispatch, self._check_owner = (
            operator,
            dispatch,
            check_owner,
        )
        self._closed = False
        self._executing = False
        self._release = weakref.finalize(self, release)

    @property
    def before(self) -> Observation:
        return self._before

    @property
    def action(self) -> Action:
        return self._action

    def _check(self) -> None:
        if self._closed or self._executing:
            raise ControlError("prepared step is closed, consumed or already executing")
        self._check_owner()

    def close(self) -> None:
        if self._executing:
            raise ControlError("cannot close an executing preparation")
        self._closed = True
        self._release()

    def __enter__(self) -> Self:
        self._check()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    async def continue_step(self) -> StepResult:
        self._check()
        self._executing = True
        retain = False
        try:
            async with self._operator.watching(expected_epoch=self._epoch):
                try:
                    self._operator.authorize(
                        self.action, geometry=self.before.geometry, epoch=self._epoch
                    )
                except ApprovalRequired as request:
                    request.prepared = self
                    raise
                return await self._dispatch()
        except ApprovalRequired:
            retain = True
            raise
        finally:
            self._executing = False
            if not retain:
                self.close()


class ObservationError(RuntimeError):
    """A post-dispatch observation failed; retain dispatch evidence for callers."""

    def __init__(
        self, *, before: Observation, action: Action, acknowledgement: Acknowledgement
    ) -> None:
        self.before = before
        self.action = action
        self.acknowledgement = acknowledgement
        super().__init__(
            "post-dispatch observation failed; dispatch must not be replayed"
        )


def _uncertain(
    action: Action, *, code: Literal["timeout", "transport_error"], message: str
) -> Acknowledgement:
    return Acknowledgement(
        run_id=action.run_id,
        action_id=action.action_id,
        target_id=action.target_id,
        connection_generation=action.connection_generation,
        acknowledged_at=datetime.now(UTC),
        status="uncertain",
        application="unknown",
        error=ActionError(code=code, message=message),
    )


async def _send_once(
    backend: Backend, action: Action, *, timeout_seconds: float | None = None
) -> Acknowledgement:
    """Shared correlation/uncertainty boundary, with no journal or replay policy."""
    try:
        acknowledgement = Acknowledgement.model_validate(
            await asyncio.wait_for(
                backend.send(action),
                timeout=min(action.timeout_seconds, timeout_seconds)
                if timeout_seconds is not None
                else action.timeout_seconds,
            )
        )
    except (TimeoutError, ConnectionError) as error:
        acknowledgement = _uncertain(
            action,
            code="timeout" if isinstance(error, TimeoutError) else "transport_error",
            message="dispatch outcome unavailable; do not replay automatically",
        )
    except ValidationError:
        acknowledgement = _uncertain(
            action,
            code="transport_error",
            message="invalid acknowledgement; do not replay automatically",
        )
    if (
        acknowledgement.run_id,
        acknowledgement.action_id,
        acknowledgement.target_id,
        acknowledgement.connection_generation,
    ) != (
        action.run_id,
        action.action_id,
        action.target_id,
        action.connection_generation,
    ):
        acknowledgement = _uncertain(
            action,
            code="transport_error",
            message="acknowledgement identifies another dispatch; do not replay",
        )
    return acknowledgement


async def execute_step(
    *,
    task: AgentTask,
    backend: Backend,
    model: Model,
    run_id: str,
    action_id: str,
    operator: OperatorContext | None = None,
) -> StepResult:
    """Prepare once and dispatch, or raise ApprovalRequired with its continuation."""
    prepared = await prepare_step(
        task=task,
        backend=backend,
        model=model,
        run_id=run_id,
        action_id=action_id,
        operator=operator,
    )
    try:
        return await prepared.continue_step()
    except ApprovalRequired:
        raise
    except BaseException:
        prepared.close()
        raise


async def prepare_step(
    *,
    task: AgentTask,
    backend: Backend,
    model: Model,
    run_id: str,
    action_id: str,
    operator: OperatorContext | None = None,
) -> PreparedStep:
    """Host-only preparation retaining the exact image/action and target lease."""
    if operator is None:
        raise ControlError("a trusted host operator context is required")
    epoch = operator.ledger.ready()
    status = BackendStatus.model_validate(await backend.status())
    if operator.target_id != status.target_id:
        raise ControlError("operator context belongs to another target")
    owner = LocalOwner(run_id=run_id, target_id=status.target_id)
    try:
        async with operator.watching(expected_epoch=epoch):
            before, action = await _prepare_ephemeral(
                task=task,
                backend=backend,
                model=model,
                run_id=run_id,
                action_id=action_id,
                target_id=status.target_id,
            )
            operator.ledger.check_epoch(epoch)
        return PreparedStep(
            before=before,
            action=action,
            epoch=epoch,
            operator=operator,
            dispatch=lambda: _dispatch_ephemeral(
                backend=backend,
                before=before,
                action=action,
                operator=operator,
                epoch=epoch,
            ),
            check_owner=owner.check,
            release=owner.close,
        )
    except BaseException:
        owner.close()
        raise


async def _prepare_ephemeral(
    *,
    task: AgentTask,
    backend: Backend,
    model: Model,
    run_id: str,
    action_id: str,
    target_id: str,
) -> tuple[Observation, Action]:
    task = AgentTask.model_validate(task)
    before = Observation.model_validate(await backend.observe())
    if before.target_id != target_id:
        raise ContractViolation(
            "wrong_target", "observation does not match owned target"
        )
    proposal = ActionProposal.model_validate(
        await model.propose(task=task, observation=before)
    )
    if proposal.operation.kind not in task.allowed_actions:
        raise ContractViolation(
            "invalid_action", "operation is not allowed by this task"
        )
    action = Action(
        operation=proposal.operation,
        timeout_seconds=proposal.timeout_seconds,
        risk=proposal.risk,
        expected_postcondition=proposal.expected_postcondition,
        run_id=run_id,
        action_id=action_id,
        target_id=before.target_id,
        observation_id=before.observation_id,
        connection_generation=before.connection_generation,
    )
    return before, action


async def _dispatch_ephemeral(
    *,
    backend: Backend,
    before: Observation,
    action: Action,
    operator: OperatorContext,
    epoch: int,
) -> StepResult:
    token = operator.ledger.claim(action, epoch=epoch, provenance="ephemeral")
    acknowledgement = await _send_once(backend, action)
    operator.ledger.finish(
        token,
        evidence=acknowledgement.model_dump_json(),
        known=acknowledgement.status != "uncertain",
        idle=await input_idle(backend),
    )
    after = None
    if acknowledgement.status in {"applied", "accepted"}:
        try:
            after = Observation.model_validate(await backend.observe())
        except Exception as error:
            raise ObservationError(
                before=before, action=action, acknowledgement=acknowledgement
            ) from error
    return StepResult(
        before=before,
        action=action,
        acknowledgement=acknowledgement,
        after=after,
    )
