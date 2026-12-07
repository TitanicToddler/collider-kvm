"""Private bounded-loop state; never a model or agent-tool input."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Literal, Self

from pydantic import Field, model_validator

from collider_kvm.journal.models import (
    AgentPauseBinding,
    BudgetExceeded,
    JournalRecord,
    ResumeError,
)

if TYPE_CHECKING:
    from collider_kvm.journal import Journal

JOB_SCHEMA = (
    "CREATE TABLE job (singleton INTEGER PRIMARY KEY CHECK(singleton=1), state_json TEXT NOT NULL)",
    "CREATE TABLE commands (id TEXT PRIMARY KEY, method TEXT NOT NULL, digest TEXT NOT NULL, result_json TEXT)",
)


class JobPolicy(JournalRecord):
    max_steps: int = Field(default=20, ge=1, le=1000)
    max_commands: int = Field(default=128, ge=1, le=2048)
    binding: str = Field(min_length=1, max_length=4096)


class JobState(JournalRecord):
    policy: JobPolicy
    revision: int = Field(default=0, ge=0)
    steps: tuple[str, ...] = Field(default=(), max_length=1000)
    phase: Literal[
        "ready",
        "running",
        "working",
        "paused",
        "interrupted",
        "approval_required",
        "operator_required",
        "model_complete",
        "cancelled",
        "exhausted",
        "error",
    ] = "ready"
    reason: str = Field(default="configured", max_length=1024)
    pause_epoch: int | None = Field(default=None, ge=0)
    pause_token: str | None = Field(default=None, min_length=1, max_length=128)
    pause_scope: AgentPauseBinding | None = None
    recovery_required: bool = False
    resume_epoch: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def pause_provenance(self) -> Self:
        if self.phase == "paused":
            if self.pause_epoch is None or self.pause_token is None:
                raise ValueError("paused job requires pause provenance")
        elif (
            self.pause_epoch is not None
            or self.pause_token is not None
            or self.pause_scope is not None
        ):
            raise ValueError("pause provenance outside paused phase")
        return self


class JobStore:
    def __init__(self, journal: Journal) -> None:
        self.journal = journal

    def read(self) -> JobState | None:
        row = self.journal._db.execute("SELECT state_json FROM job").fetchone()
        return JobState.model_validate_json(row[0]) if row else None

    def _write(
        self, state: JobState, kind: str, reference: str | None = None
    ) -> JobState:
        state = JobState.model_validate(
            state.model_copy(update={"revision": state.revision + 1})
        )
        self.journal._db.execute(
            "INSERT INTO job VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET state_json=excluded.state_json",
            (state.model_dump_json(),),
        )
        self.journal._write(self.journal._tick(self.journal._read()), kind, reference)
        return state

    def configure(self, policy: JobPolicy) -> JobState:
        with self.journal._transaction():
            current = self.read()
            if current is not None:
                if current.policy != policy:
                    raise ResumeError("job binding or lifetime limits changed")
                return current
            if self.journal.actions() or self.journal.reservations():
                raise ResumeError(
                    "a pre-loop journal requires an explicit host migration"
                )
            return self._write(JobState(policy=policy), "job_configured")

    def update(
        self,
        *,
        phase: JobStatePhase,
        reason: str,
        pause_epoch: int | None = None,
        pause_token: str | None = None,
        pause_scope: AgentPauseBinding | None = None,
        recovery_required: bool | None = None,
        resume_epoch: int | None = None,
    ) -> JobState:
        with self.journal._transaction():
            state = self.read()
            assert state is not None
            return self._write(
                state.model_copy(
                    update={
                        "phase": phase,
                        "reason": reason[:1024],
                        "pause_epoch": pause_epoch,
                        "pause_token": pause_token,
                        "pause_scope": pause_scope,
                        "resume_epoch": resume_epoch,
                        "recovery_required": state.recovery_required
                        if recovery_required is None
                        else recovery_required,
                    }
                ),
                "job_phase",
            )

    def require_recovery(self, reason: str) -> None:
        with self.journal._transaction():
            state = self.read()
            assert state is not None
            changes: dict[str, object] = {"recovery_required": True}
            if state.phase not in {"paused", "cancelled"}:
                changes.update(phase="interrupted", reason=reason)
            self._write(state.model_copy(update=changes), "job_recovery_required")

    def reserve_step(self) -> str:
        with self.journal._transaction():
            state = self.read()
            assert state is not None
            self.journal._limits(self.journal._tick(self.journal._read()))
            if len(state.steps) >= state.policy.max_steps:
                raise BudgetExceeded("persistent job step budget exhausted")
            action_id = f"agent-step:{len(state.steps) + 1}"
            self._write(
                state.model_copy(
                    update={
                        "steps": (*state.steps, action_id),
                        "phase": "working",
                        "reason": "decision_reserved",
                    }
                ),
                "job_step",
                action_id,
            )
            return action_id

    def reserve_command(
        self, request_id: str, method: str, arguments_json: str
    ) -> str | None:
        """None means newly accepted; a duplicate never executes twice."""
        digest = hashlib.sha256(arguments_json.encode()).hexdigest()
        with self.journal._transaction():
            prior = self.journal._db.execute(
                "SELECT method,digest,result_json FROM commands WHERE id=?",
                (request_id,),
            ).fetchone()
            if prior is not None:
                if tuple(prior[:2]) != (method, digest):
                    raise ResumeError("request ID reused with different arguments")
                return (
                    prior[2]
                    or '{"code":"request_incomplete","reason":"inspect status; do not replay"}'
                )
            state = self.read()
            assert state is not None
            if (
                self.journal._db.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
                >= state.policy.max_commands
            ):
                raise BudgetExceeded("persistent command budget exhausted")
            self.journal._db.execute(
                "INSERT INTO commands VALUES (?,?,?,NULL)", (request_id, method, digest)
            )
            self._write(state, "job_command", request_id)
        return None

    def finish_command(self, request_id: str, result_json: str) -> None:
        with self.journal._transaction():
            state = self.read()
            assert state is not None
            if len(result_json) > 65_536:
                raise ValueError("command result metadata is too large")
            changed = self.journal._db.execute(
                "UPDATE commands SET result_json=? WHERE id=? AND result_json IS NULL",
                (result_json, request_id),
            ).rowcount
            if changed != 1:
                raise ResumeError("command result is missing or already committed")
            self._write(state, "job_command_result", request_id)

    def validate(self) -> None:
        state = self.read()
        rows = self.journal._db.execute(
            "SELECT kind,reference FROM events WHERE kind LIKE 'job_%' ORDER BY seq"
        ).fetchall()
        commands = self.journal._db.execute(
            "SELECT id,result_json FROM commands ORDER BY rowid"
        ).fetchall()
        if state is None:
            if rows or commands:
                raise ResumeError("job history exists without job state")
            return
        steps = tuple(r[1] for r in rows if r[0] == "job_step")
        requests = [r[1] for r in rows if r[0] == "job_command"]
        results = [r[1] for r in rows if r[0] == "job_command_result"]
        if (
            state.revision != len(rows)
            or state.steps != steps
            or len(set(steps)) != len(steps)
            or len(steps) > state.policy.max_steps
            or len(commands) > state.policy.max_commands
            or [r[0] for r in commands] != requests
            or len(results) != len(set(results))
            or {r[0] for r in commands if r[1] is not None} != set(results)
        ):
            raise ResumeError("job accounting/history is inconsistent")


JobStatePhase = Literal[
    "ready",
    "running",
    "working",
    "paused",
    "interrupted",
    "approval_required",
    "operator_required",
    "model_complete",
    "cancelled",
    "exhausted",
    "error",
]
