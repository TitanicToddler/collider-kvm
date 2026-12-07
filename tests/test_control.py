"""Trusted authority, cross-run quarantine and stop semantics for both runtimes."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import pytest

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    Action,
    ActionProposal,
    AgentTask,
    Dimensions,
    KeyPress,
    Observation,
)
from collider_kvm.control import (
    ApprovalRequired,
    ControlError,
    OperatorContext,
    TargetLedger,
    TargetQuarantinedError,
)
from collider_kvm.journal import Journal
from collider_kvm.journal.models import PendingActionError, Resources
from collider_kvm.runtime import PreparedStep, StepResult, execute_step, prepare_step
from collider_kvm.runtime.durable import DurableExecutor
from tests.journal_helpers import journal_task
from tests.runtime_helpers import fixture_operator

Variant = Literal["ephemeral", "durable"]


async def _step(
    variant: Variant,
    path: Path,
    backend: MockBackend,
    operator: OperatorContext | None,
    *,
    model: MockModel | None = None,
    run_id: str = "run",
    action_id: str = "action",
) -> StepResult:
    if variant == "ephemeral":
        return await execute_step(
            task=journal_task(),
            backend=backend,
            operator=operator,
            model=model or MockModel(),
            run_id=run_id,
            action_id=action_id,
        )
    with Journal(
        path,
        run_id=run_id,
        target_id=(await backend.status()).target_id,
        task_version="1",
        task=journal_task(),
    ) as journal:
        return await DurableExecutor(journal, backend, operator=operator).step(
            model=model or MockModel(), action_id=action_id, model_bound=Resources()
        )


async def step(
    variant: Variant,
    path: Path,
    backend: MockBackend,
    operator: OperatorContext | None,
    **kwargs: Any,
) -> StepResult:
    # These rejection-only tests abandon their preparation explicitly. Approval
    # redemption tests below and in test_control_continuation keep the live handle.
    try:
        return await _step(variant, path, backend, operator, **kwargs)
    except ApprovalRequired as request:
        assert request.prepared is not None
        request.prepared.close()
        raise


@asynccontextmanager
async def preparation(
    variant: Variant, path: Path, backend: MockBackend, operator: OperatorContext
) -> AsyncIterator[PreparedStep]:
    if variant == "ephemeral":
        with await prepare_step(
            task=journal_task(),
            backend=backend,
            model=MockModel(),
            run_id="run",
            action_id="action",
            operator=operator,
        ) as item:
            yield item
    else:
        with Journal(
            path,
            run_id="run",
            target_id=operator.target_id,
            task_version="1",
            task=journal_task(),
        ) as journal:
            with await DurableExecutor(
                journal, backend, operator=operator
            ).prepare_step(
                model=MockModel(), action_id="action", model_bound=Resources()
            ) as item:
                yield item


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
def test_low_risk_model_text_cannot_supply_host_authority(
    tmp_path: Path, variant: Variant
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        with pytest.raises(ControlError):
            await step(variant, tmp_path / "missing", backend, None)
        operator = OperatorContext(
            target_id=target.target_id,
            phase="unknown disk selection",
            resource="disk serial A",
        )
        with pytest.raises(ControlError, match="approval"):
            await step(variant, tmp_path / "unknown", backend, operator)
        assert target.received_keys == []
        assert operator.ledger.state()[2] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
@pytest.mark.parametrize(
    "mismatch", ["key", "target", "generation", "geometry", "resource", "run", "action"]
)
def test_approval_is_exact_and_changes_invalidate_it(
    tmp_path: Path, variant: Variant, mismatch: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        context = OperatorContext(
            target_id=target.target_id,
            phase="erase confirmation",
            resource="disk serial A",
        )
        async with preparation(variant, tmp_path / "run", backend, context) as item:
            action, geometry = item.action, item.before.geometry
            if mismatch == "target":
                with pytest.raises(ControlError):
                    context.approve(
                        action.model_copy(update={"target_id": "other"}),
                        geometry=geometry,
                    )
                return
            changes: dict[str, object] = {}
            if mismatch == "key":
                changes["operation"] = KeyPress(key="ESC")
            if mismatch == "generation":
                changes["connection_generation"] = 2
            if mismatch == "run":
                changes["run_id"] = "other"
            if mismatch == "action":
                changes["action_id"] = "other"
            context.approve(action.model_copy(update=changes), geometry=geometry)
            if mismatch == "resource":
                context.set_phase(phase="erase confirmation", resource="disk serial B")
            if mismatch == "geometry":
                await backend.resize(
                    geometry.model_copy(
                        update={"native": Dimensions(width=2, height=1)}
                    )
                )
                result = await item.continue_step()
                assert result.acknowledgement.error is not None
                assert result.acknowledgement.error.code == "stale_observation"
            else:
                with pytest.raises(ControlError):
                    await item.continue_step()
            assert target.received_keys == []

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
def test_exact_host_approval_is_single_use(tmp_path: Path, variant: Variant) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        context = OperatorContext(
            target_id=target.target_id,
            phase="erase confirmation",
            resource="disk serial A",
        )
        async with preparation(variant, tmp_path / "first", backend, context) as item:
            context.approve(item.action, geometry=item.before.geometry)
            assert (await item.continue_step()).acknowledgement.status == "applied"
            with pytest.raises(ControlError, match="consumed"):
                await item.continue_step()
        with pytest.raises(ControlError):
            await step(variant, tmp_path / "second", backend, context)
        assert target.received_keys == ["ENTER"]

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
@pytest.mark.parametrize("stop", ["pause", "cancel", "takeover"])
def test_operator_stop_during_planning_cancels_and_prevents_dispatch(
    tmp_path: Path, variant: Variant, stop: str
) -> None:
    async def scenario() -> None:
        target = MockTarget()
        backend = MockBackend(target)
        context = fixture_operator(target.target_id)
        entered = asyncio.Event()

        class WaitingModel(MockModel):
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                entered.set()
                await asyncio.Event().wait()
                return await super().propose(task=task, observation=observation)

        pending = asyncio.create_task(
            step(variant, tmp_path / "first", backend, context, model=WaitingModel())
        )
        await entered.wait()
        getattr(context, stop)()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 1)
        with pytest.raises(ControlError):
            await step(variant, tmp_path / "second", backend, context, run_id="other")
        assert target.received_keys == []
        assert context.ledger.state()[2] is None
        context.resume()
        await step(variant, tmp_path / "third", backend, context, run_id="next")
        assert target.received_keys == ["ENTER"]

    asyncio.run(scenario())


@pytest.mark.parametrize("variant", ["ephemeral", "durable"])
def test_ambiguous_input_blocks_new_run_database_and_ephemeral_until_trusted_resolution(
    tmp_path: Path, variant: Variant
) -> None:
    async def scenario() -> None:
        target = MockTarget()

        class LostAck(MockBackend):
            async def send(self, action: Action):  # type: ignore[no-untyped-def]
                await super().send(action)
                raise ConnectionError("lost ACK")

        backend = LostAck(target)
        context = fixture_operator(target.target_id)
        first = await step(variant, tmp_path / "first", backend, context)
        assert first.acknowledgement.status == "uncertain"
        token = context.ledger.state()[2]
        assert token is not None
        replacement = MockBackend(target)
        for next_variant in ("ephemeral", "durable"):
            with pytest.raises(TargetQuarantinedError):
                await step(
                    next_variant,
                    tmp_path / "next",
                    replacement,
                    fixture_operator(target.target_id),
                    run_id="new",
                )
        context.resume()
        assert context.ledger.state()[2] == token
        context.pause()
        with pytest.raises(ControlError):
            await context.resolve(replacement, expected_token="wrong", reason="inspect")
        await context.resolve(
            replacement,
            expected_token=token,
            reason="operator independently inspected resulting fixture; abandon old action",
        )
        context.resume()
        await step(
            "ephemeral", tmp_path / "unused", replacement, context, run_id="resolved"
        )
        assert target.received_keys == ["ENTER", "ENTER"]
        with sqlite3.connect(context.ledger.path) as db:
            events = db.execute("SELECT kind FROM events").fetchall()
            assert ("operator_resolution",) in events
        if variant == "durable":
            with Journal(
                tmp_path / "first",
                run_id="run",
                target_id=target.target_id,
                task_version="1",
                task=journal_task(),
            ) as old:
                assert old.actions()[0].acknowledgement == first.acknowledgement
                with pytest.raises(PendingActionError):
                    old.ready()

    asyncio.run(scenario())


def test_unknown_target_bootstrap_requires_explicit_review_even_if_model_risk_low() -> (
    None
):
    identity = f"legacy:{uuid4().hex}"
    ledger = TargetLedger(identity)
    assert ledger.state()[0] == "paused" and ledger.state()[2] is not None
    # Constructing a different synthetic wrapper with the same string must not
    # clear the migration review or any old unresolved command.
    MockBackend(MockTarget(), target_id=identity)
    with pytest.raises(TargetQuarantinedError):
        ledger.ready()


@pytest.mark.parametrize("prefix", ["mock", "legacy-device"])
def test_unknown_explicit_mock_identity_never_receives_fresh_provenance(
    prefix: str,
) -> None:
    async def scenario() -> None:
        identity = f"{prefix}:{uuid4().hex}"
        backend = MockBackend(MockTarget(), target_id=identity)
        operator = fixture_operator(identity)
        assert operator.ledger.state()[0] == "paused"
        token = operator.ledger.state()[2]
        assert token is not None and token.startswith("bootstrap:")
        with pytest.raises(TargetQuarantinedError):
            await execute_step(
                task=journal_task(),
                backend=backend,
                model=MockModel(),
                run_id="explicit",
                action_id="first",
                operator=operator,
            )
        # A new default incarnation cannot clear the explicit identity's review.
        MockBackend(MockTarget())
        assert operator.ledger.state()[2] == token

    asyncio.run(scenario())
