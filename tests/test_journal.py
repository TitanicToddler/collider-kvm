import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from collider_kvm.agent.mock import MockModel
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import (
    Acknowledgement,
    Action,
    ActionProposal,
    AgentTask,
    Observation,
)
from collider_kvm.journal import APPLICATION_ID
from collider_kvm.journal.models import (
    ArtifactUnavailable,
    BudgetExceeded,
    Checkpoint,
    JournalError,
    OwnershipError,
    PendingActionError,
    Resources,
    ResumeError,
)
from collider_kvm.runtime import ObservationError
from collider_kvm.runtime.durable import DispatchPersistenceError
from tests.journal_helpers import action_for, journal_task, open_journal
from tests.runtime_helpers import FixtureExecutor as DurableExecutor
from tests.runtime_helpers import fixture_step as execute_step


def test_real_runtime_commits_resource_reservation_and_intent_before_io(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run.sqlite"
    target = MockTarget()
    with open_journal(path, retain_images=True) as run:
        identity = run.state().target_id

        class Backend(MockBackend):
            async def send(self, action: Action) -> Acknowledgement:
                with sqlite3.connect(path) as reader:
                    row = reader.execute(
                        "SELECT intent_json,ack_json FROM actions"
                    ).fetchone()
                    assert (
                        Action.model_validate_json(row[0]) == action and row[1] is None
                    )
                    state = json.loads(
                        reader.execute("SELECT state_json FROM runs").fetchone()[0]
                    )
                    assert state["usage"]["actions"] == 1
                    assert state["checkpoint"]["phase"] == "intent"
                assert target.received_keys == []
                return await super().send(action)

        class Policy:
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                assert task == journal_task()
                assert set(task.model_dump()) == {
                    "schema_version",
                    "task_id",
                    "goal",
                    "allowed_actions",
                    "budgets",
                }
                with sqlite3.connect(path) as reader:
                    bound, actual = reader.execute(
                        "SELECT bound_json,actual_json FROM reservations"
                    ).fetchone()
                    assert Resources.model_validate_json(bound).model_tokens == 10
                    assert actual is None
                return ActionProposal(
                    operation=action_for(run, observation).operation, risk="low"
                )

        result = asyncio.run(
            DurableExecutor(run, Backend(target, target_id=identity)).step(
                model=Policy(),
                action_id="one",
                model_bound=Resources(
                    model_calls=1, model_tokens=10, cost_microusd=100
                ),
            )
        )
        assert target.confirmed and target.received_keys == ["ENTER"]
        assert result.acknowledgement.status == "applied"
        (entry,) = run.actions()
        assert (
            entry.action == result.action
            and entry.acknowledgement == result.acknowledgement
        )
        assert (
            result.after is not None
            and entry.after_observation_id == result.after.observation_id
        )
        assert run.load_observation(result.before.observation_id) == result.before
        assert run.pending() == () and run.state().usage.actions == 1
        assert run.reservations()[0].actual is None
        assert not any(
            row[1] == "image_png"
            for row in run._db.execute("PRAGMA table_info(observations)")
        )
        assert result.before.image_png not in path.read_bytes()
    with open_journal(path, retain_images=True) as reopened:
        assert reopened.actions() == (entry,)
        assert reopened.state().usage.model_tokens == 10


@pytest.mark.parametrize("applied", [False, True])
def test_unknown_effect_is_durable_and_blocks_any_new_step(
    tmp_path: Path, applied: bool
) -> None:
    path = tmp_path / "run.sqlite"
    target = MockTarget()
    with open_journal(path) as run:

        class Failing(MockBackend):
            async def send(self, action: Action) -> Acknowledgement:
                if applied:
                    await super().send(action)
                raise ConnectionError("private transport cause")

        executor = DurableExecutor(
            run, Failing(target, target_id=run.state().target_id)
        )
        result = asyncio.run(
            executor.step(model=MockModel(), action_id="one", model_bound=Resources())
        )
        assert result.acknowledgement.status == "uncertain" and result.after is None
        assert target.confirmed is applied
    with open_journal(path) as resumed:
        assert len(resumed.pending()) == 1 and resumed.state().usage.actions == 1
        with pytest.raises(PendingActionError):
            asyncio.run(
                DurableExecutor(resumed, MockBackend(target)).step(
                    model=MockModel(), action_id="different", model_bound=Resources()
                )
            )
        assert target.received_keys == (["ENTER"] if applied else [])


def test_followup_failure_keeps_original_ack_and_before_reference(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run.sqlite"
    with open_journal(path) as run:

        class FailingObserve(MockBackend):
            captures = 0

            async def observe(self) -> Observation:
                self.captures += 1
                if self.captures == 2:
                    raise OSError("private follow-up failure")
                return await super().observe()

        backend = FailingObserve(MockTarget(), target_id=run.state().target_id)
        with pytest.raises(ObservationError) as failure:
            asyncio.run(
                DurableExecutor(run, backend).step(
                    model=MockModel(), action_id="one", model_bound=Resources()
                )
            )
        (entry,) = run.actions()
        assert entry.acknowledgement == failure.value.acknowledgement
        assert entry.action == failure.value.action
        assert (
            entry.observation_error == "OSError" and entry.after_observation_id is None
        )
        assert (
            entry.acknowledgement is not None
            and entry.acknowledgement.status == "applied"
        )
    with open_journal(path) as resumed:
        assert resumed.actions() == (entry,) and resumed.pending() == ()


def test_reservations_and_all_budgets_are_cumulative_without_refunds(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run.sqlite"
    task = journal_task(max_model_tokens=25)
    with open_journal(path, task=task) as run:
        for identity in ("one", "two"):
            run.reserve_model(
                identity, Resources(model_calls=1, model_tokens=10, cost_microusd=100)
            )
        run.settle_model(
            "one", Resources(model_calls=1, model_tokens=4, cost_microusd=10)
        )
        assert run.state().usage.model_tokens == 20
    with open_journal(path, task=task) as resumed:
        assert resumed.state().usage.model_calls == 2
        assert resumed.state().usage.cost_microusd == 200
        assert resumed.reservations()[1].actual is None
        with pytest.raises(BudgetExceeded):
            resumed.reserve_model("three", Resources(model_calls=1, model_tokens=10))
        assert len(resumed.reservations()) == 2
        resumed.settle_model(
            "two", Resources(model_calls=1, model_tokens=40, cost_microusd=1_100)
        )
        assert resumed.state().usage.model_tokens == 50
        assert resumed.state().usage.cost_microusd == 1_200
        with pytest.raises(BudgetExceeded):
            resumed.ready()
        with pytest.raises(JournalError):
            resumed.settle_model("two", Resources())


@pytest.mark.parametrize(
    "field,value",
    [
        ("model_calls", -1),
        ("model_calls", True),
        ("model_tokens", 1.0),
        ("cost_microusd", float("nan")),
        ("cost_microusd", float("inf")),
        ("model_calls", 2**63),
    ],
)
def test_invalid_resource_usage_cannot_modify_accounting(
    tmp_path: Path, field: str, value: Any
) -> None:
    with open_journal(tmp_path / "run.sqlite") as run:
        before = run.state()
        with pytest.raises(ValidationError):
            run.reserve_model("invalid", Resources().model_copy(update={field: value}))
        assert run._read() == before and run.reservations() == ()


def test_action_budget_and_unique_ids_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "run.sqlite"
    task = journal_task(max_actions=1)
    with open_journal(path, task=task) as run:
        target = MockTarget()
        backend = MockBackend(target, target_id=run.state().target_id)
        asyncio.run(
            DurableExecutor(run, backend).step(
                model=MockModel(), action_id="one", model_bound=Resources()
            )
        )
    with open_journal(path, task=task) as resumed:
        with pytest.raises(BudgetExceeded):
            asyncio.run(
                DurableExecutor(resumed, backend).step(
                    model=MockModel(), action_id="one", model_bound=Resources()
                )
            )
        assert target.received_keys == ["ENTER"] and resumed.state().usage.actions == 1


def test_duration_includes_downtime_and_rejects_backward_clock(tmp_path: Path) -> None:
    path = tmp_path / "run.sqlite"
    now = 100.0
    task = journal_task(max_duration_seconds=10.0)
    with open_journal(path, task=task, clock=lambda: now) as run:
        now = 105.0
        assert run.state().usage.elapsed_seconds == 5.0
    now = 108.0
    with open_journal(path, task=task, clock=lambda: now) as resumed:
        assert resumed.state().usage.elapsed_seconds == 8.0
        now = 111.0
        with pytest.raises(BudgetExceeded):
            resumed.ready()
        assert resumed.state().usage.elapsed_seconds == 11.0
    now = 110.0
    with pytest.raises(ResumeError, match="backward"):
        open_journal(path, task=task, clock=lambda: now)
    now = 112.0
    with open_journal(path, task=task, clock=lambda: now) as resumed:
        assert resumed.state().usage.elapsed_seconds == 12.0


@pytest.mark.parametrize(
    "change", ["task_version", "run_id", "target_id", "task", "retain_images"]
)
def test_resume_rejects_changed_identity_task_and_limits_without_mutation(
    tmp_path: Path, change: str
) -> None:
    path = tmp_path / "run.sqlite"
    with open_journal(path):
        pass
    prior = path.read_bytes()
    values = {
        "task_version": "2",
        "run_id": "other-run",
        "target_id": "other-target",
        "task": journal_task(max_actions=4),
        "retain_images": True,
    }
    with pytest.raises(ResumeError):
        open_journal(path, **{change: values[change]})
    assert path.read_bytes() == prior
    with open_journal(path) as resumed:
        assert resumed.actions() == ()


@pytest.mark.parametrize(
    "version,application", [(4, APPLICATION_ID), (0, APPLICATION_ID), (1, 42)]
)
def test_future_old_or_foreign_schema_is_not_silently_migrated(
    tmp_path: Path, version: int, application: int
) -> None:
    path = tmp_path / "run.sqlite"
    with open_journal(path):
        pass
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version={version}")
        connection.execute(f"PRAGMA application_id={application}")
    prior = path.read_bytes()
    with pytest.raises(ResumeError):
        open_journal(path)
    assert path.read_bytes() == prior


@pytest.mark.parametrize("failure", ["missing", "invalid", "omitted"])
def test_artifact_gaps_are_explicit_and_never_fabricate_an_observation(
    tmp_path: Path, failure: str
) -> None:
    with open_journal(
        tmp_path / "run.sqlite", retain_images=failure != "omitted"
    ) as run:
        frame = asyncio.run(
            MockBackend(MockTarget(), target_id=run.state().target_id).observe()
        )
        run.record_observation(frame)
        if failure != "omitted":
            image = next(run.artifacts.root.glob("*.png"))
            if failure == "missing":
                image.unlink()
            else:
                image.write_bytes(b"not a PNG")
        with pytest.raises(ArtifactUnavailable) as error:
            run.load_observation(frame.observation_id)
        assert error.value.reason == failure
        assert run._db.execute("SELECT count(*) FROM observations").fetchone()[0] == 1


def test_failed_metadata_commit_leaves_an_explicit_orphan_not_partial_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "run.sqlite"
    with open_journal(path, retain_images=True) as run:
        frame = asyncio.run(
            MockBackend(MockTarget(), target_id=run.state().target_id).observe()
        )
        before = run.state()

        def fail(*args: object) -> None:
            raise OSError("injected metadata write failure")

        with monkeypatch.context() as patch:
            patch.setattr(run, "_write", fail)
            with pytest.raises(OSError):
                run.record_observation(frame)
        assert run._read() == before
        assert len(list(run.artifacts.root.glob("*.png"))) == 1
        with pytest.raises(JournalError, match="reference"):
            run.load_observation(frame.observation_id)
    with open_journal(path, retain_images=True) as resumed:
        assert resumed._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"


@pytest.mark.parametrize(
    "progress", ["[]", '{"value":NaN}', '{"value":1e999}', "not json"]
)
def test_invalid_checkpoint_leaves_prior_state_intact(
    tmp_path: Path, progress: str
) -> None:
    with open_journal(tmp_path / "run.sqlite") as run:
        before = run.state()
        with pytest.raises((ValidationError, ValueError)):
            run.checkpoint(progress, expected_revision=before.revision)
        assert run._read() == before


def test_checkpoint_preserves_pending_action_and_rejects_stale_update(
    tmp_path: Path,
) -> None:
    with open_journal(tmp_path / "run.sqlite") as run:
        frame = asyncio.run(
            MockBackend(MockTarget(), target_id=run.state().target_id).observe()
        )
        run.record_observation(frame)
        run.begin_action(action_for(run, frame))
        state = run.state()
        run.checkpoint(
            '{"phase":"visible confirmation"}', expected_revision=state.revision
        )
        assert run._read().checkpoint.phase == "intent" and len(run.pending()) == 1
        with pytest.raises(JournalError, match="revision"):
            run.checkpoint("{}", expected_revision=state.revision)
        assert (
            run._read().checkpoint.progress_json
            == Checkpoint(
                progress_json='{"phase":"visible confirmation"}'
            ).progress_json
        )


def test_one_owner_covers_database_run_target_and_rejects_closed_handles(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run.sqlite"
    with open_journal(path) as run:
        for overrides in ({}, {"run_id": "other"}, {"target_id": "other"}):
            with pytest.raises(OwnershipError):
                open_journal(tmp_path / "different.sqlite", **overrides)
        assert run.state().usage.actions == 0
    with pytest.raises(OwnershipError):
        run.state()
    with open_journal(path):
        pass


def test_active_io_prevents_close_and_competing_executor_operations(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        path = tmp_path / "run.sqlite"
        with open_journal(path) as run:
            entered, never = asyncio.Event(), asyncio.Event()

            class Blocked(MockBackend):
                async def send(self, action: Action) -> Acknowledgement:
                    entered.set()
                    await never.wait()
                    raise AssertionError("not released")

            executor = DurableExecutor(
                run, Blocked(MockTarget(), target_id=run.state().target_id)
            )
            pending = asyncio.create_task(
                executor.step(
                    model=MockModel(), action_id="one", model_bound=Resources()
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1)
            with pytest.raises(OwnershipError):
                run.close()
            with pytest.raises(OwnershipError):
                await DurableExecutor(run, executor._backend).observe()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert run.pending()[0].acknowledgement is not None
        with open_journal(path) as resumed:
            assert resumed.pending()[0].acknowledgement is not None

    asyncio.run(scenario())


def test_ephemeral_runtime_cannot_bypass_a_durable_target_or_run_owner(
    tmp_path: Path,
) -> None:
    with open_journal(tmp_path / "run.sqlite") as run:

        class Backend(MockBackend):
            observations = 0

            async def observe(self) -> Observation:
                self.observations += 1
                return await super().observe()

        target = MockTarget()
        backend = Backend(target, target_id=run.state().target_id)
        with pytest.raises(OwnershipError):
            asyncio.run(
                execute_step(
                    task=journal_task(),
                    backend=backend,
                    model=MockModel(),
                    run_id="other-run",
                    action_id="one",
                )
            )
        assert backend.observations == 0 and target.received_keys == []


@pytest.mark.parametrize(
    "budget,bound",
    [
        ({"max_model_calls": 0}, Resources(model_calls=1)),
        ({"max_model_tokens": 4}, Resources(model_calls=1, model_tokens=5)),
        ({"max_cost_usd": 0.0000009}, Resources(model_calls=1, cost_microusd=1)),
    ],
)
def test_each_resource_cap_stops_before_calling_the_policy(
    tmp_path: Path, budget: dict[str, Any], bound: Resources
) -> None:
    with open_journal(tmp_path / "run.sqlite", task=journal_task(**budget)) as run:

        class NoCall:
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                raise AssertionError("budget violation reached policy")

        target = MockTarget()
        with pytest.raises(BudgetExceeded):
            asyncio.run(
                DurableExecutor(
                    run, MockBackend(target, target_id=run.state().target_id)
                ).step(model=NoCall(), action_id="one", model_bound=bound)
            )
        assert run.actions() == () and run.reservations() == ()
        assert target.received_keys == []


def test_unknown_policy_failure_retains_reserved_resources_across_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run.sqlite"
    with open_journal(path) as run:

        class FailedPolicy:
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                raise OSError("unknown external model outcome")

        with pytest.raises(OSError):
            asyncio.run(
                DurableExecutor(
                    run, MockBackend(MockTarget(), target_id=run.state().target_id)
                ).step(
                    model=FailedPolicy(),
                    action_id="one",
                    model_bound=Resources(
                        model_calls=1, model_tokens=20, cost_microusd=50
                    ),
                )
            )
    with open_journal(path) as resumed:
        assert resumed.state().usage.model_calls == 1
        assert resumed.state().usage.model_tokens == 20
        assert resumed.state().usage.cost_microusd == 50
        assert resumed.reservations()[0].actual is None and resumed.actions() == ()


def test_ack_commit_failure_retains_dispatch_evidence_and_pending_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "run.sqlite"
    target = MockTarget()
    with open_journal(path) as run:

        def failed_commit(ack: Acknowledgement) -> None:
            raise OSError("database acknowledgement commit failed")

        monkeypatch.setattr(run, "record_acknowledgement", failed_commit)
        with pytest.raises(DispatchPersistenceError) as failure:
            asyncio.run(
                DurableExecutor(
                    run, MockBackend(target, target_id=run.state().target_id)
                ).step(model=MockModel(), action_id="one", model_bound=Resources())
            )
        assert target.confirmed and failure.value.acknowledgement.status == "applied"
        assert run.pending()[0].action == failure.value.action
    with open_journal(path) as resumed:
        assert resumed.pending()[0].acknowledgement is None
        assert target.received_keys == ["ENTER"]


def test_invalid_capture_is_not_committed_or_sent_to_a_policy(tmp_path: Path) -> None:
    with open_journal(tmp_path / "run.sqlite", retain_images=True) as run:

        class InvalidImage(MockBackend):
            async def observe(self) -> Observation:
                frame = await super().observe()
                return frame.model_copy(update={"image_png": b"not PNG"})

        with pytest.raises(ArtifactUnavailable, match="invalid"):
            asyncio.run(
                DurableExecutor(
                    run, InvalidImage(MockTarget(), target_id=run.state().target_id)
                ).step(model=MockModel(), action_id="one", model_bound=Resources())
            )
        assert run.reservations() == () and run.actions() == ()
        assert run._db.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
        assert not run.artifacts.root.exists()


def test_nonempty_unversioned_database_is_not_adopted(tmp_path: Path) -> None:
    path = tmp_path / "foreign.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unrelated(value TEXT)")
        db.execute("INSERT INTO unrelated VALUES ('keep')")
    prior = path.read_bytes()
    with pytest.raises(ResumeError):
        open_journal(path)
    assert path.read_bytes() == prior


@pytest.mark.parametrize("first_outcome", ["failed", "cancelled", "completed"])
def test_runtime_duplicate_id_after_reopen_preserves_original_attempt(
    tmp_path: Path, first_outcome: str
) -> None:
    async def scenario() -> None:
        path = tmp_path / "run.sqlite"
        target = MockTarget()
        entered, never = asyncio.Event(), asyncio.Event()
        calls = 0

        class Policy:
            async def propose(
                self, *, task: AgentTask, observation: Observation
            ) -> ActionProposal:
                nonlocal calls
                calls += 1
                entered.set()
                if first_outcome == "failed":
                    raise OSError("unknown policy outcome")
                if first_outcome == "cancelled":
                    await never.wait()
                return await MockModel().propose(task=task, observation=observation)

        policy = Policy()
        bound = Resources(model_calls=1, model_tokens=10, cost_microusd=100)
        with open_journal(path) as run:
            backend = MockBackend(target, target_id=run.state().target_id)
            attempt = asyncio.create_task(
                DurableExecutor(run, backend).step(
                    model=policy, action_id="same-id", model_bound=bound
                )
            )
            if first_outcome == "cancelled":
                await asyncio.wait_for(entered.wait(), timeout=1)
                attempt.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await attempt
            elif first_outcome == "failed":
                with pytest.raises(OSError, match="unknown policy outcome"):
                    await attempt
            else:
                assert (await attempt).acknowledgement.status == "applied"
            usage = run.state().usage
            entries, reservations = run.actions(), run.reservations()
            assert calls == 1 and usage.model_calls == 1
            assert usage.model_tokens == 10 and usage.cost_microusd == 100

        with open_journal(path) as resumed:
            with pytest.raises(JournalError, match="reservation ID.*single-use"):
                await DurableExecutor(resumed, backend).step(
                    model=policy, action_id="same-id", model_bound=bound
                )
            assert calls == 1
            assert target.received_keys == (
                ["ENTER"] if first_outcome == "completed" else []
            )
            assert resumed.state().usage == usage
            assert resumed.actions() == entries
            assert resumed.reservations() == reservations

    asyncio.run(scenario())


def test_direct_duplicate_reservation_rolls_back_without_new_charge(
    tmp_path: Path,
) -> None:
    with open_journal(tmp_path / "run.sqlite") as run:
        run.reserve_model(
            "same-id", Resources(model_calls=1, model_tokens=10, cost_microusd=100)
        )
        before, reservations = run._read(), run.reservations()
        with pytest.raises(JournalError, match="reservation ID.*single-use"):
            run.reserve_model(
                "same-id", Resources(model_calls=1, model_tokens=20, cost_microusd=200)
            )
        assert run._read() == before and run.reservations() == reservations
        assert run._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_direct_duplicate_action_keeps_original_intent_ack_and_charge(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        with open_journal(tmp_path / "run.sqlite") as run:
            target = MockTarget()
            backend = MockBackend(target, target_id=run.state().target_id)
            result = await DurableExecutor(run, backend).step(
                model=MockModel(), action_id="same-id", model_bound=Resources()
            )
            fresh = await backend.observe()
            run.record_observation(fresh)
            before, entries = run._read(), run.actions()
            duplicate = result.action.model_copy(
                update={"observation_id": fresh.observation_id}
            )
            with pytest.raises(JournalError, match="action ID.*single-use"):
                run.begin_action(duplicate)
            assert run._read() == before and run.actions() == entries
            assert target.received_keys == ["ENTER"]
            assert run._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    asyncio.run(scenario())


def test_unrelated_sqlite_integrity_failure_is_not_reclassified(tmp_path: Path) -> None:
    with open_journal(tmp_path / "run.sqlite") as run:
        frame = asyncio.run(
            MockBackend(MockTarget(), target_id=run.state().target_id).observe()
        )
        # A missing observation reference is not a duplicate-ID failure.
        action = action_for(run, frame)
        before = run._read()
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            run.begin_action(action)
        assert run._read() == before and run.actions() == ()
        assert run._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
