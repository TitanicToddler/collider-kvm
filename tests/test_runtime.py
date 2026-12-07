import asyncio
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionKind,
    ActionProposal,
    AgentTask,
    ContractViolation,
    KeyPress,
    Observation,
    TaskBudgets,
)
from collider_kvm.runtime import ObservationError, StepResult
from tests.runtime_helpers import fixture_step as execute_step


def _task(*, allowed: tuple[ActionKind, ...] = ("key_press",)) -> AgentTask:
    return AgentTask(
        task_id="test-task",
        goal="test goal",
        allowed_actions=allowed,
        budgets=TaskBudgets(
            max_actions=1,
            max_duration_seconds=10.0,
            max_model_calls=1,
            max_model_tokens=0,
            max_cost_usd=0.0,
        ),
    )


def test_step_passes_public_inputs_binds_envelope_and_dispatches_once_in_order() -> (
    None
):
    events: list[str] = []
    observations: list[Observation] = []
    actions: list[Action] = []
    proposal = ActionProposal(operation=KeyPress(key="ENTER"), risk="low")

    class RecordingBackend(MockBackend):
        async def observe(self) -> Observation:
            events.append("observe")
            observation = await super().observe()
            observations.append(observation)
            return observation

        async def send(self, action: Action) -> Acknowledgement:
            events.append("send")
            actions.append(action)
            return await super().send(action)

    class RecordingModel:
        async def propose(
            self, *, task: AgentTask, observation: Observation
        ) -> ActionProposal:
            assert task == _task()
            assert observation == observations[0]
            events.append("propose")
            return proposal

    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=RecordingBackend(MockTarget()),
            model=RecordingModel(),
            run_id="test-run",
            action_id="test-action",
        )
    )
    assert events == ["observe", "propose", "send", "observe"]
    assert result.before == observations[0]
    assert result.after == observations[1]
    assert actions == [result.action]
    assert result.action.operation == proposal.operation
    assert result.action.run_id == "test-run"
    assert result.action.action_id == "test-action"
    assert result.action.target_id == result.before.target_id
    assert result.action.observation_id == result.before.observation_id
    assert result.action.connection_generation == result.before.connection_generation
    assert result.acknowledgement.status == "applied"


@pytest.mark.parametrize("apply_before_failure", [False, True])
@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError])
def test_dispatch_failure_preserves_unknown_application_without_replay(
    apply_before_failure: bool, failure: type[TimeoutError] | type[ConnectionError]
) -> None:
    target = MockTarget()

    class FailingBackend(MockBackend):
        dispatches = 0
        observations = 0

        async def observe(self) -> Observation:
            self.observations += 1
            return await super().observe()

        async def send(self, action: Action) -> Acknowledgement:
            self.dispatches += 1
            if apply_before_failure:
                await super().send(action)
            raise failure("acknowledgement unavailable")

    backend = FailingBackend(target)
    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=backend,
            model=MockModel(),
            run_id="run",
            action_id="action",
        )
    )
    assert backend.dispatches == 1
    assert backend.observations == 1
    assert target.confirmed is apply_before_failure
    assert target.received_keys == (["ENTER"] if apply_before_failure else [])
    assert result.after is None
    assert result.acknowledgement.status == "uncertain"
    assert result.acknowledgement.application == "unknown"
    assert result.acknowledgement.error is not None
    assert result.acknowledgement.error.code == (
        "timeout" if failure is TimeoutError else "transport_error"
    )
    assert result.acknowledgement.action_id == result.action.action_id


@pytest.mark.parametrize("apply_before_timeout", [False, True])
def test_declared_timeout_cancels_wait_without_claiming_non_application(
    apply_before_timeout: bool,
) -> None:
    target = MockTarget()

    class UnresponsiveBackend(MockBackend):
        dispatches = 0
        cancelled = False

        async def send(self, action: Action) -> Acknowledgement:
            self.dispatches += 1
            if apply_before_timeout:
                await super().send(action)
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled = True
            raise AssertionError("the unresponsive send must be cancelled")

    class ShortWaitModel:
        async def propose(
            self, *, task: AgentTask, observation: Observation
        ) -> ActionProposal:
            return ActionProposal(
                operation=KeyPress(key="ENTER"), risk="low", timeout_seconds=0.01
            )

    backend = UnresponsiveBackend(target)
    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=backend,
            model=ShortWaitModel(),
            run_id="run",
            action_id="action",
        )
    )
    assert backend.dispatches == 1
    assert backend.cancelled
    assert target.confirmed is apply_before_timeout
    assert result.acknowledgement.application == "unknown"
    assert result.acknowledgement.error is not None
    assert result.acknowledgement.error.code == "timeout"
    assert result.after is None


def test_timeout_awaits_controlled_adapter_cleanup_without_detached_dispatch() -> None:
    async def scenario() -> None:
        cancellation_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        dispatch_active = asyncio.Event()
        dispatch_finished = asyncio.Event()
        target = MockTarget()

        class CleanupBackend(MockBackend):
            dispatches = 0
            observations = 0

            async def observe(self) -> Observation:
                self.observations += 1
                return await super().observe()

            async def send(self, action: Action) -> Acknowledgement:
                self.dispatches += 1
                dispatch_active.set()
                try:
                    await super().send(action)
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cancellation_started.set()
                        await release_cleanup.wait()
                        raise
                    raise AssertionError("the unresponsive send must be cancelled")
                finally:
                    dispatch_active.clear()
                    dispatch_finished.set()

        class ShortWaitModel:
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                return ActionProposal(
                    operation=KeyPress(key="ENTER"), risk="low", timeout_seconds=0.02
                )

        backend = CleanupBackend(target)
        step: asyncio.Task[StepResult] = asyncio.create_task(
            execute_step(
                task=_task(),
                backend=backend,
                model=ShortWaitModel(),
                run_id="run",
                action_id="action",
            )
        )
        try:
            # Only execute_step's declared timeout can initiate this cancellation.
            await asyncio.wait_for(cancellation_started.wait(), timeout=1.0)
            assert dispatch_active.is_set()
            assert not dispatch_finished.is_set()
            # Keep cleanup blocked beyond cancellation; shield avoids a second
            # cancellation of the dispatch when this independent safety wait ends.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(step), timeout=0.02)
            assert not step.done()
            assert dispatch_active.is_set()
            assert backend.dispatches == 1
        finally:
            release_cleanup.set()
            result = await asyncio.wait_for(step, timeout=1.0)
            await asyncio.wait_for(dispatch_finished.wait(), timeout=1.0)

        assert not dispatch_active.is_set()
        assert backend.dispatches == 1
        assert backend.observations == 1
        assert target.received_keys == ["ENTER"]
        assert target.confirmed
        assert result.after is None
        assert result.acknowledgement.status == "uncertain"
        assert result.acknowledgement.application == "unknown"
        assert result.acknowledgement.error is not None
        assert result.acknowledgement.error.code == "timeout"
        assert result.acknowledgement.action_id == result.action.action_id

    asyncio.run(asyncio.wait_for(scenario(), timeout=3.0))


def test_reconnect_during_proposal_preserves_correlated_stale_connection_rejection() -> (
    None
):
    target = MockTarget()

    class RecordingBackend(MockBackend):
        dispatches = 0
        observations = 0

        async def observe(self) -> Observation:
            self.observations += 1
            return await super().observe()

        async def send(self, action: Action) -> Acknowledgement:
            self.dispatches += 1
            return await super().send(action)

    backend = RecordingBackend(target)

    class ReconnectingModel:
        async def propose(
            self, *, task: AgentTask, observation: Observation
        ) -> ActionProposal:
            await backend.reconnect()
            return ActionProposal(operation=KeyPress(key="ENTER"), risk="low")

    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=backend,
            model=ReconnectingModel(),
            run_id="run",
            action_id="action",
        )
    )
    status = asyncio.run(backend.status())
    assert status.connection_generation == result.before.connection_generation + 1
    assert result.action.connection_generation == result.before.connection_generation
    assert result.acknowledgement.status == "rejected"
    assert result.acknowledgement.application == "not_applied"
    assert result.acknowledgement.error is not None
    assert result.acknowledgement.error.code == "stale_connection"
    assert result.acknowledgement.run_id == result.action.run_id
    assert result.acknowledgement.action_id == result.action.action_id
    assert result.acknowledgement.target_id == result.action.target_id
    assert result.acknowledgement.connection_generation == (
        result.action.connection_generation
    )
    assert result.after is None
    assert backend.observations == 1
    assert backend.dispatches == 1
    assert target.received_keys == []
    assert not target.confirmed


def test_model_failure_does_not_dispatch() -> None:
    target = MockTarget()

    class FailingModel:
        async def propose(
            self, *, task: AgentTask, observation: Observation
        ) -> ActionProposal:
            raise RuntimeError("no model response")

    with pytest.raises(RuntimeError, match="no model response"):
        asyncio.run(
            execute_step(
                task=_task(),
                backend=MockBackend(target),
                model=FailingModel(),
                run_id="run",
                action_id="action",
            )
        )
    assert target.received_keys == []
    assert target.confirmed is False


def test_task_allow_list_rejects_before_dispatch() -> None:
    target = MockTarget()
    with pytest.raises(ContractViolation) as rejected:
        asyncio.run(
            execute_step(
                task=_task(allowed=("release_all",)),
                backend=MockBackend(target),
                model=MockModel(),
                run_id="run",
                action_id="action",
            )
        )
    assert rejected.value.error.code == "invalid_action"
    assert target.received_keys == []


def test_model_cannot_supply_dispatch_envelope_fields() -> None:
    target = MockTarget()

    class ForgingModel:
        async def propose(
            self, *, task: AgentTask, observation: Observation
        ) -> ActionProposal:
            return Action(
                operation=KeyPress(key="ENTER"),
                risk="low",
                run_id="forged-run",
                action_id="forged-action",
                target_id="another-target",
                observation_id="stale-observation",
                connection_generation=999,
            )

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        asyncio.run(
            execute_step(
                task=_task(),
                backend=MockBackend(target),
                model=ForgingModel(),
                run_id="actual-run",
                action_id="actual-action",
            )
        )
    assert target.received_keys == []


def test_runtime_revalidates_model_records_before_dispatch() -> None:
    target = MockTarget()

    class InvalidModel:
        async def propose(
            self, *, task: AgentTask, observation: Observation
        ) -> ActionProposal:
            return ActionProposal.model_construct(
                operation=KeyPress(key="ENTER"), risk="low", timeout_seconds=0.0
            )

    with pytest.raises(ValidationError, match="greater than 0"):
        asyncio.run(
            execute_step(
                task=_task(),
                backend=MockBackend(target),
                model=InvalidModel(),
                run_id="run",
                action_id="action",
            )
        )
    assert target.received_keys == []


def test_rejected_operation_returns_typed_evidence_without_second_observation() -> None:
    target = MockTarget()
    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=MockBackend(target),
            model=MockModel(key="unsupported"),
            run_id="run",
            action_id="action",
        )
    )
    assert result.acknowledgement.status == "rejected"
    assert result.acknowledgement.application == "not_applied"
    assert result.acknowledgement.error is not None
    assert result.acknowledgement.error.code == "unsupported_operation"
    assert result.after is None
    assert target.confirmed is False
    assert target.received_keys == []


def test_accepted_acknowledgement_remains_unknown_after_observation() -> None:
    target = MockTarget()

    class AcceptingBackend(MockBackend):
        async def send(self, action: Action) -> Acknowledgement:
            return Acknowledgement(
                run_id=action.run_id,
                action_id=action.action_id,
                target_id=action.target_id,
                connection_generation=action.connection_generation,
                acknowledged_at=datetime.now(UTC),
                status="accepted",
                application="unknown",
            )

    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=AcceptingBackend(target),
            model=MockModel(),
            run_id="run",
            action_id="action",
        )
    )
    assert result.acknowledgement.status == "accepted"
    assert result.acknowledgement.application == "unknown"
    assert result.after is not None
    assert result.after.image_png == result.before.image_png
    assert target.confirmed is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "other-run"),
        ("action_id", "other-action"),
        ("target_id", "other-target"),
        ("connection_generation", 999),
    ],
)
def test_mismatched_acknowledgement_cannot_claim_applied(
    field: str,
    value: str | int,
) -> None:
    target = MockTarget()

    class MismatchingBackend(MockBackend):
        observations = 0

        async def observe(self) -> Observation:
            self.observations += 1
            return await super().observe()

        async def send(self, action: Action) -> Acknowledgement:
            acknowledgement = await super().send(action)
            return acknowledgement.model_copy(update={field: value})

    backend = MismatchingBackend(target)
    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=backend,
            model=MockModel(),
            run_id="run",
            action_id="action",
        )
    )
    assert target.received_keys == ["ENTER"]
    assert target.confirmed
    assert backend.observations == 1
    assert result.after is None
    assert result.acknowledgement.status == "uncertain"
    assert result.acknowledgement.application == "unknown"
    assert result.acknowledgement.error is not None
    assert result.acknowledgement.error.code == "transport_error"
    assert result.acknowledgement.run_id == "run"
    assert result.acknowledgement.action_id == "action"
    assert result.acknowledgement.target_id == result.before.target_id
    assert result.acknowledgement.connection_generation == (
        result.before.connection_generation
    )


def test_malformed_acknowledgement_cannot_claim_applied() -> None:
    target = MockTarget()

    class MalformedBackend(MockBackend):
        async def send(self, action: Action) -> Acknowledgement:
            acknowledgement = await super().send(action)
            return acknowledgement.model_copy(update={"application": "unknown"})

    result = asyncio.run(
        execute_step(
            task=_task(),
            backend=MalformedBackend(target),
            model=MockModel(),
            run_id="run",
            action_id="action",
        )
    )
    assert target.received_keys == ["ENTER"]
    assert result.after is None
    assert result.acknowledgement.status == "uncertain"
    assert result.acknowledgement.error is not None
    assert result.acknowledgement.error.code == "transport_error"


def test_followup_observation_failure_retains_acknowledgement_without_replay() -> None:
    target = MockTarget()

    class FailingObserveBackend(MockBackend):
        observations = 0

        async def observe(self) -> Observation:
            self.observations += 1
            if self.observations == 2:
                raise TimeoutError("capture unavailable")
            return await super().observe()

    with pytest.raises(ObservationError) as failed:
        asyncio.run(
            execute_step(
                task=_task(),
                backend=FailingObserveBackend(target),
                model=MockModel(),
                run_id="run",
                action_id="action",
            )
        )
    assert isinstance(failed.value.__cause__, TimeoutError)
    assert failed.value.acknowledgement.status == "applied"
    assert failed.value.acknowledgement.action_id == failed.value.action.action_id
    assert failed.value.before.observation_id == failed.value.action.observation_id
    assert target.received_keys == ["ENTER"]
    assert target.confirmed
