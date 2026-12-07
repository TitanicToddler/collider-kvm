"""Private local journal and executor ownership; never a planner API."""

import asyncio
import base64
import json
import math
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Self

from collider_kvm.contracts import Acknowledgement, Action, AgentTask, Observation
from collider_kvm.journal.artifacts import ArtifactStore, validate_png
from collider_kvm.journal.jobs import JOB_SCHEMA, JobStore
from collider_kvm.journal.models import (
    BudgetExceeded,
    Checkpoint,
    JournalError,
    JournalRecord,
    OwnershipError,
    PendingActionError,
    Resources,
    ResumeError,
    RunState,
    Usage,
)
from collider_kvm.journal.ownership import LocalOwner
from collider_kvm.journal.recovery import RECOVERY_SCHEMA, RecoveryStore

SCHEMA_VERSION = 3
APPLICATION_ID = 0x434B564D
SCHEMA = (
    "CREATE TABLE runs (singleton INTEGER PRIMARY KEY CHECK(singleton=1), state_json TEXT NOT NULL)",
    "CREATE TABLE observations (id TEXT PRIMARY KEY, metadata_json TEXT NOT NULL, digest TEXT)",
    "CREATE TABLE actions (id TEXT PRIMARY KEY, observation_id TEXT NOT NULL REFERENCES observations(id), intent_json TEXT NOT NULL, ack_json TEXT, after_id TEXT REFERENCES observations(id), observation_error TEXT)",
    "CREATE TABLE reservations (id TEXT PRIMARY KEY, bound_json TEXT NOT NULL, actual_json TEXT)",
    "CREATE TABLE events (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, reference TEXT, state_json TEXT NOT NULL)",
)


class ActionEntry(JournalRecord):
    action: Action
    acknowledgement: Acknowledgement | None
    after_observation_id: str | None
    observation_error: str | None


class Reservation(JournalRecord):
    reservation_id: str
    bound: Resources
    actual: Resources | None


class Journal:
    """One run/database, one local owner, synchronous short explicit transactions.

    Unknown intents/reservations are retained on reopen. This store has no replay,
    ambiguity-resolution, approval, native input cleanup, or provider authority.
    """

    def __init__(
        self,
        path: Path,
        *,
        run_id: str,
        target_id: str,
        task_version: str,
        task: AgentTask,
        retain_images: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        now = self._now()
        requested = RunState(
            run_id=run_id,
            target_id=target_id,
            task_version=task_version,
            task=AgentTask.model_validate(task),
            retain_images=retain_images,
            created_wall=now,
            last_wall=now,
        )
        self.path = path.resolve()
        self._owner = LocalOwner(
            database=self.path, run_id=requested.run_id, target_id=requested.target_id
        )
        self._closed = False
        self._operation_lock = asyncio.Lock()
        self._live_observation: Observation | None = None
        self._connection: sqlite3.Connection | None = None
        self.artifacts = ArtifactStore(Path(str(self.path) + ".images"))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.path.exists():
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(fd)
            connection = sqlite3.connect(self.path, timeout=0, isolation_level=None)
            self._connection = connection
            connection.row_factory = sqlite3.Row
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            application = connection.execute("PRAGMA application_id").fetchone()[0]
            tables = connection.execute(
                "SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
            fresh = version == 0 and application == 0 and not tables
            if not fresh and (
                version not in (1, 2, SCHEMA_VERSION) or application != APPLICATION_ID
            ):
                raise ResumeError(
                    "unsupported/foreign journal schema; no migration applied"
                )
            connection.execute("PRAGMA foreign_keys=ON")
            mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            connection.execute("PRAGMA synchronous=EXTRA")
            if (
                mode != "delete"
                or connection.execute("PRAGMA synchronous").fetchone()[0] != 3
            ):
                raise ResumeError("required SQLite durability settings unavailable")
            with self._transaction():
                if fresh:
                    for statement in SCHEMA:
                        connection.execute(statement)
                    for statement in RECOVERY_SCHEMA:
                        connection.execute(statement)
                    for statement in JOB_SCHEMA:
                        connection.execute(statement)
                    connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    connection.execute(
                        "INSERT INTO runs VALUES (1, ?)", (requested.model_dump_json(),)
                    )
                    connection.execute(
                        "INSERT INTO events(kind,state_json) VALUES ('created',?)",
                        (requested.model_dump_json(),),
                    )
                elif version == 1:
                    if {row[0] for row in tables} != {
                        "runs",
                        "observations",
                        "actions",
                        "reservations",
                        "events",
                    }:
                        raise ResumeError("unexpected v1 schema; no migration applied")
                    for statement in RECOVERY_SCHEMA:
                        connection.execute(statement)
                    for statement in JOB_SCHEMA:
                        connection.execute(statement)
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version == 2:
                    if {row[0] for row in tables} != {
                        "runs",
                        "observations",
                        "actions",
                        "reservations",
                        "events",
                        "recovery_state",
                        "resolutions",
                    }:
                        raise ResumeError("unexpected v2 schema; no migration applied")
                    for statement in JOB_SCHEMA:
                        connection.execute(statement)
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                state = self._read()
                if (
                    state.run_id,
                    state.target_id,
                    state.task_version,
                    state.task,
                    state.retain_images,
                ) != (
                    requested.run_id,
                    requested.target_id,
                    requested.task_version,
                    requested.task,
                    requested.retain_images,
                ):
                    raise ResumeError(
                        "run identity, task/version/budgets, or capture policy changed"
                    )
                self._tick(state)
                if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ResumeError("journal integrity check failed")
                if connection.execute("PRAGMA foreign_key_check").fetchall():
                    raise ResumeError("journal reference integrity check failed")
                self._validate_accounting()
                self.recovery.validate()
                self.jobs.validate()
        except BaseException:
            if self._connection is not None:
                self._connection.close()
            self._owner.close()
            self._closed = True
            raise

    def _now(self) -> float:
        value = self._clock()
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise JournalError("clock must be a finite nonnegative wall time")
        return float(value)

    @property
    def _db(self) -> sqlite3.Connection:
        self._owner.check()
        if self._connection is None or self._closed:
            raise JournalError("journal is closed")
        return self._connection

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    def _read(self) -> RunState:
        row = self._db.execute(
            "SELECT state_json FROM runs WHERE singleton=1"
        ).fetchone()
        if row is None:
            raise ResumeError("journal run record is missing")
        return RunState.model_validate_json(row[0])

    def _tick(self, state: RunState) -> RunState:
        now = self._now()
        if now < state.last_wall or now < state.created_wall:
            raise ResumeError(
                "host wall clock moved backward; run budget cannot be resumed"
            )
        usage = Usage.model_validate(
            {
                **state.usage.model_dump(),
                "elapsed_seconds": max(
                    state.usage.elapsed_seconds, now - state.created_wall
                ),
            }
        )
        return RunState.model_validate(
            {**state.model_dump(), "last_wall": now, "usage": usage}
        )

    def _write(self, state: RunState, kind: str, reference: str | None = None) -> None:
        state = RunState.model_validate(
            {**state.model_dump(), "revision": state.revision + 1}
        )
        encoded = state.model_dump_json()
        self._db.execute("UPDATE runs SET state_json=? WHERE singleton=1", (encoded,))
        self._db.execute(
            "INSERT INTO events(kind,reference,state_json) VALUES (?,?,?)",
            (kind, reference, encoded),
        )

    def state(self) -> RunState:
        with self._transaction():
            self._write(self._tick(self._read()), "clock")
        return self._read()

    @staticmethod
    def _limits(
        state: RunState, *, actions: int = 0, resources: Resources | None = None
    ) -> None:
        resources = resources if resources is not None else Resources()
        usage, limit = state.usage, state.task.budgets
        micros = int(
            (Decimal(str(limit.max_cost_usd)) * 1_000_000).to_integral_value(
                rounding=ROUND_FLOOR
            )
        )
        if (
            usage.actions + actions > limit.max_actions
            or usage.elapsed_seconds >= limit.max_duration_seconds
            or usage.model_calls + resources.model_calls > limit.max_model_calls
            or usage.model_tokens + resources.model_tokens > limit.max_model_tokens
            or usage.cost_microusd + resources.cost_microusd > micros
        ):
            raise BudgetExceeded(
                "cumulative run budget exhausted; no external call permitted"
            )

    def ready(self) -> RunState:
        state = self.state()
        self.recovery.require_ready()
        if self.unresolved():
            raise PendingActionError(
                "pending/uncertain action requires reconciliation; no replay"
            )
        self._limits(state, actions=1)
        return state

    def remaining_seconds(self) -> float:
        state = self.state()
        self._limits(state)
        return state.task.budgets.max_duration_seconds - state.usage.elapsed_seconds

    def actions(self) -> tuple[ActionEntry, ...]:
        result = []
        for row in self._db.execute("SELECT * FROM actions ORDER BY rowid"):
            action = Action.model_validate_json(row["intent_json"])
            if (row["id"], row["observation_id"]) != (
                action.action_id,
                action.observation_id,
            ):
                raise ResumeError("journal action references are inconsistent")
            result.append(
                ActionEntry(
                    action=action,
                    acknowledgement=Acknowledgement.model_validate_json(row["ack_json"])
                    if row["ack_json"] is not None
                    else None,
                    after_observation_id=row["after_id"],
                    observation_error=row["observation_error"],
                )
            )
        return tuple(result)

    def pending(self) -> tuple[ActionEntry, ...]:
        return tuple(
            entry
            for entry in self.actions()
            if entry.acknowledgement is None
            or entry.acknowledgement.status == "uncertain"
        )

    @property
    def recovery(self) -> RecoveryStore:
        return RecoveryStore(self)

    @property
    def jobs(self) -> JobStore:
        return JobStore(self)

    def unresolved(self) -> tuple[ActionEntry, ...]:
        """Operational pending set; pending() retains original immutable evidence."""
        resolved = self.recovery.resolved_ids()
        return tuple(
            entry for entry in self.pending() if entry.action.action_id not in resolved
        )

    def reservations(self) -> tuple[Reservation, ...]:
        return tuple(
            Reservation(
                reservation_id=row["id"],
                bound=Resources.model_validate_json(row["bound_json"]),
                actual=Resources.model_validate_json(row["actual_json"])
                if row["actual_json"] is not None
                else None,
            )
            for row in self._db.execute("SELECT * FROM reservations ORDER BY rowid")
        )

    def _validate_accounting(self) -> None:
        state = self._read()
        totals = [0, 0, 0]
        for reservation in self.reservations():
            for index, field in enumerate(
                ("model_calls", "model_tokens", "cost_microusd")
            ):
                totals[index] += max(
                    getattr(reservation.bound, field),
                    getattr(reservation.actual, field) if reservation.actual else 0,
                )
        if (
            state.usage.actions,
            state.usage.model_calls,
            state.usage.model_tokens,
            state.usage.cost_microusd,
        ) != (len(self.actions()), *totals):
            raise ResumeError("journal accounting is inconsistent")
        actions = self.actions()
        for entry in actions:
            if (
                entry.action.run_id != state.run_id
                or entry.action.target_id != state.target_id
            ):
                raise ResumeError("journal action identity is inconsistent")
            if entry.acknowledgement is not None:
                self._correlate(entry.action, entry.acknowledgement)
        expected_phase = "ready"
        last_id = None
        if actions:
            last = actions[-1]
            last_id = last.action.action_id
            expected_phase = (
                "intent"
                if last.acknowledgement is None
                else "uncertain"
                if last.acknowledgement.status == "uncertain"
                else "acknowledged"
            )
        if (state.checkpoint.phase, state.checkpoint.last_action_id) != (
            expected_phase,
            last_id,
        ):
            raise ResumeError("checkpoint does not match durable dispatch evidence")

    def record_observation(self, frame: Observation) -> None:
        frame = Observation.model_validate(frame)
        state = self._read()
        if frame.target_id != state.target_id:
            raise JournalError("observation belongs to another target")
        validate_png(frame)
        encoded = json.dumps(
            frame.model_dump(mode="json", exclude={"image_png"}), sort_keys=True
        )
        digest = self.artifacts.save(frame) if state.retain_images else None
        with self._transaction():
            prior = self._db.execute(
                "SELECT metadata_json,digest FROM observations WHERE id=?",
                (frame.observation_id,),
            ).fetchone()
            if prior is not None:
                if tuple(prior) != (encoded, digest):
                    raise JournalError(
                        "observation identity reused with different evidence"
                    )
                return
            self._db.execute(
                "INSERT INTO observations VALUES (?,?,?)",
                (frame.observation_id, encoded, digest),
            )
            state = self._tick(self._read())
            checkpoint = state.checkpoint.model_copy(
                update={"observation_id": frame.observation_id}
            )
            self._write(
                state.model_copy(update={"checkpoint": checkpoint}),
                "observation",
                frame.observation_id,
            )

    def load_observation(self, observation_id: str) -> Observation:
        row = self._db.execute(
            "SELECT metadata_json,digest FROM observations WHERE id=?",
            (observation_id,),
        ).fetchone()
        if row is None:
            raise JournalError("observation reference is missing")
        data = json.loads(row[0])
        data["image_png"] = base64.urlsafe_b64encode(
            self.artifacts.load(row[1])
        ).decode()
        frame = Observation.model_validate_json(json.dumps(data))
        if (
            frame.observation_id != observation_id
            or frame.target_id != self._read().target_id
        ):
            raise ResumeError("stored observation identity is inconsistent")
        validate_png(frame)
        return frame

    def reserve_model(self, reservation_id: str, bound: Resources) -> None:
        bound = Resources.model_validate(bound)
        if not isinstance(reservation_id, str) or not reservation_id:
            raise ValueError("reservation ID must be nonempty")
        with self._transaction():
            if (
                self._db.execute(
                    "SELECT 1 FROM reservations WHERE id=?", (reservation_id,)
                ).fetchone()
                is not None
            ):
                raise JournalError(
                    "model reservation ID already exists; IDs are single-use"
                )
            state = self._tick(self._read())
            self._limits(state, resources=bound)
            self._db.execute(
                "INSERT INTO reservations VALUES (?,?,NULL)",
                (reservation_id, bound.model_dump_json()),
            )
            usage = Usage.model_validate(
                {
                    **state.usage.model_dump(),
                    **{
                        field: getattr(state.usage, field) + getattr(bound, field)
                        for field in ("model_calls", "model_tokens", "cost_microusd")
                    },
                }
            )
            self._write(
                state.model_copy(update={"usage": usage}),
                "model_reserved",
                reservation_id,
            )

    def settle_model(self, reservation_id: str, actual: Resources) -> None:
        actual = Resources.model_validate(actual)
        with self._transaction():
            row = self._db.execute(
                "SELECT bound_json,actual_json FROM reservations WHERE id=?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise JournalError("model reservation does not exist")
            if row[1] is not None:
                if Resources.model_validate_json(row[1]) == actual:
                    return
                raise JournalError("known usage cannot be rewritten")
            bound = Resources.model_validate_json(row[0])
            state = self._tick(self._read())
            usage = Usage.model_validate(
                {
                    **state.usage.model_dump(),
                    **{
                        field: getattr(state.usage, field)
                        + max(0, getattr(actual, field) - getattr(bound, field))
                        for field in ("model_calls", "model_tokens", "cost_microusd")
                    },
                }
            )
            self._db.execute(
                "UPDATE reservations SET actual_json=? WHERE id=?",
                (actual.model_dump_json(), reservation_id),
            )
            # Preserve truthful overruns. Later calls fail budget checks; neither
            # known lower usage nor a restart refunds conservative reservations.
            self._write(
                state.model_copy(update={"usage": usage}),
                "model_settled",
                reservation_id,
            )

    def _action_state(self, action: Action, state: RunState | None = None) -> RunState:
        """Shared eligibility; begin_action rechecks inside its intent transaction."""
        if (
            self._db.execute(
                "SELECT 1 FROM actions WHERE id=?", (action.action_id,)
            ).fetchone()
            is not None
            or action.action_id in self.recovery.reserved_action_ids()
        ):
            raise JournalError("action ID already exists; IDs are single-use")
        state = self._tick(self._read()) if state is None else state
        self.recovery.require_ready(action_id=action.action_id)
        if self.unresolved():
            raise PendingActionError("unresolved dispatch prevents another action")
        if (action.run_id, action.target_id) != (
            state.run_id,
            state.target_id,
        ) or action.operation.kind not in state.task.allowed_actions:
            raise JournalError("action is outside this run/task")
        self._limits(state, actions=1)
        return state

    def preflight_action(self, action: Action) -> None:
        """Reject known ineligibility before claim; reserve no action or budget.

        The executor holds its original owner/operation lock across this call and
        claim. Persist elapsed time even on rejection. Passing is not a promise:
        begin_action remains authoritative after the separate target claim.
        """
        action = Action.model_validate(action)
        self._action_state(action, self.state())

    def begin_action(self, action: Action) -> None:
        action = Action.model_validate(action)
        with self._transaction():
            state = self._action_state(action)
            self._db.execute(
                "INSERT INTO actions(id,observation_id,intent_json) VALUES (?,?,?)",
                (action.action_id, action.observation_id, action.model_dump_json()),
            )
            usage = state.usage.model_copy(update={"actions": state.usage.actions + 1})
            checkpoint = state.checkpoint.model_copy(
                update={"phase": "intent", "last_action_id": action.action_id}
            )
            self._write(
                state.model_copy(update={"usage": usage, "checkpoint": checkpoint}),
                "intent",
                action.action_id,
            )

    @staticmethod
    def _correlate(action: Action, ack: Acknowledgement) -> None:
        if (
            action.run_id,
            action.action_id,
            action.target_id,
            action.connection_generation,
        ) != (ack.run_id, ack.action_id, ack.target_id, ack.connection_generation):
            raise JournalError("acknowledgement does not identify the recorded action")

    def record_acknowledgement(self, ack: Acknowledgement) -> None:
        ack = Acknowledgement.model_validate(ack)
        with self._transaction():
            row = self._db.execute(
                "SELECT intent_json,ack_json FROM actions WHERE id=?", (ack.action_id,)
            ).fetchone()
            if row is None:
                raise JournalError("acknowledgement has no committed intent")
            self._correlate(Action.model_validate_json(row[0]), ack)
            if row[1] is not None:
                if Acknowledgement.model_validate_json(row[1]) == ack:
                    return
                raise JournalError("dispatch evidence cannot be rewritten")
            self._db.execute(
                "UPDATE actions SET ack_json=? WHERE id=?",
                (ack.model_dump_json(), ack.action_id),
            )
            state = self._tick(self._read())
            checkpoint = state.checkpoint.model_copy(
                update={
                    "phase": "uncertain"
                    if ack.status == "uncertain"
                    else "acknowledged"
                }
            )
            self._write(
                state.model_copy(update={"checkpoint": checkpoint}),
                "acknowledgement",
                ack.action_id,
            )
            if ack.status != "uncertain":
                self.recovery.complete_continuation(ack.action_id)

    def record_after(
        self,
        action_id: str,
        frame: Observation | None,
        *,
        error_kind: str | None = None,
    ) -> None:
        if frame is not None:
            frame = Observation.model_validate(frame)
        with self._transaction():
            row = self._db.execute(
                "SELECT ack_json,after_id,observation_error FROM actions WHERE id=?",
                (action_id,),
            ).fetchone()
            if row is None or row[0] is None:
                raise JournalError(
                    "follow-up evidence requires a committed acknowledgement"
                )
            if frame is not None and Acknowledgement.model_validate_json(
                row[0]
            ).status not in {"accepted", "applied"}:
                raise JournalError(
                    "uncertain/rejected dispatch has no follow-up success evidence"
                )
            if row[1] is not None or row[2] is not None:
                if (row[1], row[2]) == (
                    frame.observation_id if frame else None,
                    error_kind,
                ):
                    return
                raise JournalError("follow-up evidence cannot be rewritten")
            self._db.execute(
                "UPDATE actions SET after_id=?, observation_error=? WHERE id=?",
                (frame.observation_id if frame else None, error_kind, action_id),
            )
            self._write(self._tick(self._read()), "after_observation", action_id)

    def checkpoint(self, progress_json: str, *, expected_revision: int) -> None:
        progress = Checkpoint(progress_json=progress_json).progress_json
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("checkpoint revision must be a nonnegative integer")
        with self._transaction():
            state = self._tick(self._read())
            if state.revision != expected_revision:
                raise JournalError("checkpoint revision changed")
            checkpoint = state.checkpoint.model_copy(update={"progress_json": progress})
            self._write(
                state.model_copy(update={"checkpoint": checkpoint}), "checkpoint"
            )

    def close(self) -> None:
        if not self._closed:
            self._owner.check()
            if self._operation_lock.locked():
                raise OwnershipError(
                    "executor I/O is still owned; await it before closing"
                )
            if self._connection is not None:
                self._connection.close()
            self._owner.close()
            self._closed = True

    def __enter__(self) -> Self:
        self._owner.check()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
