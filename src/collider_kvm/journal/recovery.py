"""Versioned recovery state/dispositions in the original run transaction domain."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import Field

from collider_kvm.agent.recovery import RecoveryAssessment
from collider_kvm.contracts import Action, Observation
from collider_kvm.contracts.actions import Operation
from collider_kvm.journal.models import (
    BudgetExceeded,
    JournalError,
    JournalRecord,
    PendingActionError,
    ResumeError,
)

if TYPE_CHECKING:
    from collider_kvm.journal import Journal

RECOVERY_SCHEMA = (
    "CREATE TABLE recovery_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), state_json TEXT NOT NULL)",
    "CREATE TABLE resolutions (id TEXT PRIMARY KEY, marker TEXT NOT NULL, action_id TEXT REFERENCES actions(id), observation_id TEXT NOT NULL REFERENCES observations(id), record_json TEXT NOT NULL, active_token TEXT UNIQUE)",
)


class RecoveryPolicy(JournalRecord):
    """Trusted host defaults; fixed for this run once recovery is configured."""

    max_attempts: int = Field(default=5, ge=1, le=20)
    max_retries: int = Field(default=1, ge=0, le=5)
    max_stalls: int = Field(default=2, ge=1, le=20)
    base_backoff_seconds: float = Field(default=0.1, ge=0, le=10)
    max_backoff_seconds: float = Field(default=2.0, ge=0, le=30)
    attempt_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    max_frame_age_seconds: float = Field(default=5.0, gt=0, le=30)
    refresh_auth: bool = False
    allow_observed_completion: bool = False
    repeatable_operations: tuple[Operation, ...] = ()


class Continuation(JournalRecord):
    """One owed plan, or its charged attempt; interruption never refunds it."""

    resolution_id: str
    phase: Literal["owed", "reserved", "interrupted", "completed"] = "owed"
    action_id: str | None = None
    retry_number: int | None = Field(default=None, ge=1, le=5)


class RecoveryState(JournalRecord):
    policy: RecoveryPolicy
    scope: str
    revision: int = Field(default=0, ge=0)
    attempts: int = Field(default=0, ge=0, le=20)
    retries: int = Field(default=0, ge=0, le=5)
    continuations: tuple[Continuation, ...] = Field(default=(), max_length=25)
    phase: Literal[
        "ready", "attempting", "settling", "complete", "operator_required", "exhausted"
    ] = "ready"
    marker: str | None = None
    decision_id: str | None = None
    next_attempt_wall: float = Field(default=0.0, ge=0)
    last_progress: str | None = None
    stalls: int = Field(default=0, ge=0, le=20)
    seen_frames: tuple[str, ...] = Field(default=(), max_length=20)
    reason: str = Field(default="configured", min_length=1, max_length=2048)


class Resolution(JournalRecord):
    resolution_id: str
    marker: str
    action: Action
    provenance: str
    observation_id: str
    generation: int = Field(gt=0)
    kind: Literal["observed_completion", "safe_retry"]
    authority: Literal["host_policy", "operator"]
    scope: str
    epoch: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=2048)
    assessment: RecoveryAssessment

    def digest(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class RecoveryStore:
    def __init__(self, journal: Journal) -> None:
        self.journal = journal

    def read(self) -> RecoveryState | None:
        row = self.journal._db.execute(
            "SELECT state_json FROM recovery_state"
        ).fetchone()
        return RecoveryState.model_validate_json(row[0]) if row else None

    def _write(
        self, state: RecoveryState, kind: str, reference: str | None = None
    ) -> RecoveryState:
        state = RecoveryState.model_validate(
            state.model_copy(update={"revision": state.revision + 1})
        )
        self.journal._db.execute(
            "INSERT INTO recovery_state VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET state_json=excluded.state_json",
            (state.model_dump_json(),),
        )
        self.journal._write(
            self.journal._tick(self.journal._read()),
            kind,
            reference or state.decision_id,
        )
        return state

    def update(self, kind: str, **changes: object) -> RecoveryState:
        if set(changes) - {"phase", "reason", "seen_frames", "last_progress", "stalls"}:
            raise ResumeError("recovery accounting/configuration cannot be reset")
        with self.journal._transaction():
            state = self.read()
            if state is None:
                raise ResumeError("recovery is not configured")
            return self._write(
                RecoveryState.model_validate(state.model_copy(update=changes)), kind
            )

    def configure(self, policy: RecoveryPolicy, scope: str) -> RecoveryState:
        policy = RecoveryPolicy.model_validate(policy)
        with self.journal._transaction():
            state = self.read()
            if state is not None:
                if state.policy != policy or state.scope != scope:
                    raise ResumeError("recovery policy/budgets changed across resume")
                return state
            return self._write(
                RecoveryState(policy=policy, scope=scope), "recovery_configured"
            )

    def begin_attempt(self, marker: str | None) -> RecoveryState:
        with self.journal._transaction():
            state = self.read()
            assert state is not None
            self.journal._limits(self.journal._tick(self.journal._read()))
            if state.phase == "settling":
                raise PendingActionError("unresolved reconciliation settlement")
            if state.marker != marker and state.phase not in {"complete", "ready"}:
                raise ResumeError(
                    "recovery marker changed during an unresolved transition"
                )
            if state.attempts >= state.policy.max_attempts:
                raise BudgetExceeded("persistent recovery attempt budget exhausted")
            delay = min(
                state.policy.max_backoff_seconds,
                state.policy.base_backoff_seconds * 2**state.attempts,
            )
            return self._write(
                state.model_copy(
                    update={
                        "phase": "attempting",
                        "attempts": state.attempts + 1,
                        "marker": marker,
                        "decision_id": None,
                        "next_attempt_wall": self.journal._now() + delay,
                        "stalls": 0 if marker != state.marker else state.stalls,
                        "reason": "prior_read_interrupted"
                        if state.phase == "attempting"
                        else "attempt_reserved",
                    }
                ),
                "recovery_attempt",
            )

    def decision(
        self,
        *,
        action: Action,
        marker: str,
        frame: Observation,
        kind: Literal["observed_completion", "safe_retry"],
        authority: Literal["host_policy", "operator"],
        scope: str,
        epoch: int,
        reason: str,
        assessment: RecoveryAssessment,
        expected_revision: int,
    ) -> Resolution:
        run = self.journal._read()
        if (action.run_id, action.target_id) != (run.run_id, run.target_id):
            raise ResumeError("resolution action identity conflicts with run")
        resolution = Resolution(
            resolution_id=uuid4().hex,
            marker=marker,
            action=action,
            provenance=str(self.journal.path),
            observation_id=frame.observation_id,
            generation=frame.connection_generation,
            kind=kind,
            authority=authority,
            scope=scope,
            epoch=epoch,
            reason=reason,
            assessment=assessment,
        )
        with self.journal._transaction():
            state = self.read()
            assert state is not None
            if (
                state.phase not in {"attempting", "operator_required"}
                or state.marker != marker
                or state.revision != expected_revision
                or state.scope != scope
                or frame.target_id != run.target_id
            ):
                raise ResumeError("recovery decision transition changed before commit")
            self.journal._limits(self.journal._tick(self.journal._read()))
            entry = next(
                (
                    e
                    for e in self.journal.actions()
                    if e.action.action_id == action.action_id
                ),
                None,
            )
            if entry is not None and entry.action != action:
                raise ResumeError("resolution does not match original immutable intent")
            self.journal._db.execute(
                "INSERT INTO resolutions VALUES (?,?,?,?,?,NULL)",
                (
                    resolution.resolution_id,
                    marker,
                    action.action_id if entry else None,
                    frame.observation_id,
                    resolution.model_dump_json(),
                ),
            )
            self._write(
                state.model_copy(
                    update={
                        "phase": "settling",
                        "marker": marker,
                        "decision_id": resolution.resolution_id,
                        "reason": reason,
                    }
                ),
                "recovery_decision",
            )
        return resolution

    def resolution(self, resolution_id: str) -> Resolution:
        row = self.journal._db.execute(
            "SELECT record_json FROM resolutions WHERE id=?", (resolution_id,)
        ).fetchone()
        if row is None:
            raise ResumeError("recovery decision is missing")
        return Resolution.model_validate_json(row[0])

    def activate(self, resolution: Resolution) -> None:
        self._require_proof(resolution)
        with self.journal._transaction():
            state = self.read()
            if (
                state is None
                or state.phase != "settling"
                or state.decision_id != resolution.resolution_id
            ):
                raise ResumeError("reconciliation transition changed before activation")
            if self.resolution(resolution.resolution_id) != resolution:
                raise ResumeError("recovery decision changed")
            self.journal._db.execute(
                "UPDATE resolutions SET active_token=? WHERE id=? AND active_token IS NULL",
                (resolution.marker, resolution.resolution_id),
            )
            self.complete_continuation(resolution.action.action_id)
            state = self.read()
            assert state is not None
            continuations = state.continuations
            if resolution.kind == "safe_retry":
                if self.continuation() is not None:
                    raise ResumeError("another recovery continuation is still owed")
                continuations = (
                    *continuations,
                    Continuation(resolution_id=resolution.resolution_id),
                )
            self._write(
                state.model_copy(
                    update={
                        "phase": "complete",
                        "reason": resolution.kind,
                        "continuations": continuations,
                    }
                ),
                "recovery_activated",
            )

    def continuation(self) -> Continuation | None:
        state = self.read()
        if state is None:
            return None
        pending = [c for c in state.continuations if c.phase in {"owed", "reserved"}]
        if len(pending) > 1:
            raise ResumeError("multiple recovery continuations are outstanding")
        return pending[0] if pending else None

    def reserve_continuation(self, action_id: str) -> None:
        """Common preparation boundary, before observation/model/approval/input."""
        self.require_ready()
        exhausted = False
        with self.journal._transaction():
            state = self.read()
            owed = self.continuation()
            if owed is None:
                return
            assert state is not None and owed.phase == "owed"
            if (
                action_id in self.reserved_action_ids()
                or self.journal._db.execute(
                    "SELECT 1 FROM actions WHERE id=? UNION ALL SELECT 1 FROM reservations WHERE id=?",
                    (action_id, f"proposal:{action_id}"),
                ).fetchone()
                is not None
                or any(c.action_id == action_id for c in state.continuations)
            ):
                raise JournalError("continuation action ID is single-use")
            self.journal._limits(self.journal._tick(self.journal._read()), actions=1)
            if state.retries >= state.policy.max_retries:
                self._write(
                    state.model_copy(
                        update={
                            "phase": "exhausted",
                            "reason": "persistent recovery retry budget exhausted",
                        }
                    ),
                    "recovery_paused",
                )
                exhausted = True
            else:
                reserved = owed.model_copy(
                    update={
                        "phase": "reserved",
                        "action_id": action_id,
                        "retry_number": state.retries + 1,
                    }
                )
                self._write(
                    state.model_copy(
                        update={
                            "retries": state.retries + 1,
                            "continuations": tuple(
                                reserved if c == owed else c
                                for c in state.continuations
                            ),
                        }
                    ),
                    "recovery_retry",
                    action_id,
                )
        if exhausted:
            raise BudgetExceeded("persistent recovery retry budget exhausted")

    def complete_continuation(self, action_id: str) -> None:
        """Called inside the ACK/activation transaction; no separate commit gap."""
        if not self.journal._db.in_transaction:
            raise ResumeError("continuation completion requires its local transaction")
        state = self.read()
        current = self.continuation()
        if (
            state is None
            or current is None
            or current.phase != "reserved"
            or current.action_id != action_id
        ):
            return
        self._write(
            state.model_copy(
                update={
                    "continuations": tuple(
                        c.model_copy(update={"phase": "completed"})
                        if c == current
                        else c
                        for c in state.continuations
                    )
                }
            ),
            "recovery_continuation_completed",
            action_id,
        )

    def refresh_continuation(self, *, satisfied: bool) -> Continuation | None:
        """Only after fresh no-marker reconciliation; rearm with a NEW charge."""
        with self.journal._transaction():
            state = self.read()
            if state is not None:
                self._validate_continuations(state)
            current = self.continuation()
            if state is None or current is None:
                return None
            if current.phase == "reserved":
                if self.journal._db.execute(
                    "SELECT 1 FROM actions WHERE id=?", (current.action_id,)
                ).fetchone():
                    raise ResumeError(
                        "reserved continuation input requires reconciliation"
                    )
                continuations = tuple(
                    c.model_copy(update={"phase": "interrupted"}) if c == current else c
                    for c in state.continuations
                )
                owed = Continuation(resolution_id=current.resolution_id)
                state = self._write(
                    state.model_copy(update={"continuations": (*continuations, owed)}),
                    "recovery_continuation_interrupted",
                    current.action_id,
                )
                current = owed
            if satisfied:
                self._write(
                    state.model_copy(
                        update={
                            "continuations": tuple(
                                c.model_copy(update={"phase": "completed"})
                                if c == current
                                else c
                                for c in state.continuations
                            )
                        }
                    ),
                    "recovery_continuation_satisfied",
                    current.resolution_id,
                )
                return None
            return current

    def resolved_ids(self) -> set[str]:
        resolved = set()
        for row in self.journal._db.execute(
            "SELECT record_json FROM resolutions WHERE active_token IS NOT NULL"
        ):
            resolution = Resolution.model_validate_json(row[0])
            self._require_proof(resolution)
            # Claim-only resolutions also carry the original immutable Action.
            resolved.add(resolution.action.action_id)
        return resolved

    def reserved_action_ids(self) -> set[str]:
        # A target claim can commit before the journal intent. Its resolved
        # envelope still consumes that ID even when no actions row ever existed.
        state = self.read()
        reserved = {
            Resolution.model_validate_json(row[0]).action.action_id
            for row in self.journal._db.execute("SELECT record_json FROM resolutions")
        }
        if state is None:
            return reserved
        return reserved | {
            c.action_id
            for c in state.continuations
            if c.phase == "interrupted" and c.action_id is not None
        }

    def latest_active(self) -> Resolution | None:
        self.validate_proofs()
        row = self.journal._db.execute(
            "SELECT record_json FROM resolutions WHERE active_token IS NOT NULL ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        return Resolution.model_validate_json(row[0]) if row else None

    def require_ready(self, *, action_id: str | None = None) -> None:
        self.validate_proofs()
        state = self.read()
        if state is not None and state.phase != "complete":
            raise PendingActionError(f"reconciliation {state.phase}: {state.reason}")
        if state is not None:
            self._validate_continuations(state)
        continuation = self.continuation()
        if continuation is not None and (
            (continuation.phase == "reserved" and action_id != continuation.action_id)
            or (continuation.phase == "owed" and action_id is not None)
        ):
            raise PendingActionError(
                "recovery continuation requires its reserved preparation or fresh reconciliation"
            )

    def validate_proofs(self) -> None:
        for row in self.journal._db.execute(
            "SELECT record_json FROM resolutions WHERE active_token IS NOT NULL"
        ):
            self._require_proof(Resolution.model_validate_json(row[0]))

    def _require_proof(self, resolution: Resolution) -> None:
        # Import at use time: control itself imports the journal package.
        from collider_kvm.control import TargetLedger

        if not TargetLedger(self.journal._read().target_id).reconciliation_matches(
            resolution_id=resolution.resolution_id,
            digest=resolution.digest(),
            token=resolution.marker,
        ):
            raise ResumeError(
                "active recovery resolution lacks exact committed target proof"
            )

    def validate(self) -> None:
        self.validate_proofs()
        state = self.read()
        run = self.journal._read()
        counts = dict(
            self.journal._db.execute(
                "SELECT kind,COUNT(*) FROM events WHERE kind LIKE 'recovery_%' GROUP BY kind"
            ).fetchall()
        )
        if state is None and counts:
            raise ResumeError("committed recovery history has no recovery state")
        if state is not None:
            if (
                state.attempts != counts.get("recovery_attempt", 0)
                or state.retries != counts.get("recovery_retry", 0)
                or state.revision != sum(counts.values())
            ):
                raise ResumeError(
                    "recovery counters/revision conflict with committed events"
                )
            if (
                state.attempts > state.policy.max_attempts
                or state.retries > state.policy.max_retries
                or len(state.seen_frames) > state.attempts
            ):
                raise ResumeError("recovery accounting is inconsistent")
            if state.phase == "settling" and state.decision_id is None:
                raise ResumeError("settling reconciliation has no decision")
            if state.decision_id is not None and state.phase in {
                "settling",
                "complete",
            }:
                decision = self.resolution(state.decision_id)
                active = self.journal._db.execute(
                    "SELECT active_token FROM resolutions WHERE id=?",
                    (state.decision_id,),
                ).fetchone()[0]
                if decision.marker != state.marker or decision.scope != state.scope:
                    raise ResumeError("current recovery decision conflicts with scope")
                if (active is not None) != (state.phase == "complete"):
                    raise ResumeError(
                        "current recovery phase conflicts with activation"
                    )
            if (
                state.phase == "complete"
                and state.marker is not None
                and state.decision_id is None
            ):
                raise ResumeError("completed marker has no recovery decision")
        if (
            counts.get("recovery_decision", 0)
            != self.journal._db.execute("SELECT COUNT(*) FROM resolutions").fetchone()[
                0
            ]
        ):
            raise ResumeError("recovery decisions conflict with committed events")
        for row in self.journal._db.execute("SELECT * FROM resolutions"):
            resolution = Resolution.model_validate_json(row["record_json"])
            if (row["id"], row["marker"], row["observation_id"]) != (
                resolution.resolution_id,
                resolution.marker,
                resolution.observation_id,
            ):
                raise ResumeError("recovery decision references are inconsistent")
            if (
                resolution.action.run_id,
                resolution.action.target_id,
                resolution.provenance,
            ) != (run.run_id, run.target_id, str(self.journal.path)):
                raise ResumeError("recovery decision identity conflicts with run")
            if (
                row["active_token"] is not None
                and row["active_token"] != resolution.marker
            ):
                raise ResumeError("recovery activation is inconsistent")
            if state is None:
                raise ResumeError("resolution exists without recovery state")
            metadata = self.journal._db.execute(
                "SELECT metadata_json FROM observations WHERE id=?",
                (resolution.observation_id,),
            ).fetchone()
            if metadata is None:
                raise ResumeError("resolution observation is missing")
            observation = json.loads(metadata[0])
            if (observation["target_id"], observation["connection_generation"]) != (
                run.target_id,
                resolution.generation,
            ):
                raise ResumeError("resolution observation identity is inconsistent")
            if (
                self.journal._db.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='recovery_decision' AND reference=?",
                    (resolution.resolution_id,),
                ).fetchone()[0]
                != 1
            ):
                raise ResumeError("recovery decision has no unique committed event")
            count = self.journal._db.execute(
                "SELECT COUNT(*) FROM events WHERE kind='recovery_activated' AND reference=?",
                (resolution.resolution_id,),
            ).fetchone()[0]
            if count != int(row["active_token"] is not None):
                raise ResumeError("recovery activation conflicts with committed event")
            if row["action_id"] is not None:
                entry = next(
                    (
                        e
                        for e in self.journal.actions()
                        if e.action.action_id == row["action_id"]
                    ),
                    None,
                )
                if entry is None or entry.action != resolution.action:
                    raise ResumeError(
                        "recovery decision changed immutable input evidence"
                    )
        if state is not None:
            self._validate_continuations(state)

    def _validate_continuations(self, state: RecoveryState) -> None:
        self.continuation()  # At most one owed/reserved plan across all resolutions.
        activated = {
            r.resolution_id: r
            for r in (
                Resolution.model_validate_json(row[0])
                for row in self.journal._db.execute(
                    "SELECT record_json FROM resolutions WHERE active_token IS NOT NULL"
                )
            )
        }
        self._validate_continuation_chain(state, activated)
        active = {key: r for key, r in activated.items() if r.kind == "safe_retry"}
        if set(active) != {c.resolution_id for c in state.continuations}:
            raise ResumeError(
                "safe-retry resolutions conflict with continuation history"
            )
        charged = [c for c in state.continuations if c.retry_number is not None]
        references = [
            row[0]
            for row in self.journal._db.execute(
                "SELECT reference FROM events WHERE kind='recovery_retry' ORDER BY seq"
            )
        ]
        if (
            len(charged) != state.retries
            or [c.retry_number for c in charged] != list(range(1, state.retries + 1))
            or [c.action_id for c in charged] != references
            or len(set(references)) != len(references)
        ):
            raise ResumeError(
                "continuation reservations conflict with committed charges"
            )
        entries = {e.action.action_id: e for e in self.journal.actions()}
        resolved = self.resolved_ids()
        for c in state.continuations:
            if (c.action_id is None) != (c.retry_number is None):
                raise ResumeError(
                    "continuation action/charge correlation is incomplete"
                )
            if c.phase == "owed" and c.action_id is not None:
                raise ResumeError("owed continuation already has a reservation")
            if c.phase in {"reserved", "interrupted"} and c.action_id is None:
                raise ResumeError("continuation lost its charged reservation")
            if c.action_id is None:
                count = self.journal._db.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='recovery_continuation_satisfied' AND reference=?",
                    (c.resolution_id,),
                ).fetchone()[0]
                if count != int(c.phase == "completed"):
                    raise ResumeError(
                        "continuation completion lacks fresh assessment history"
                    )
                continue
            for phase, kind in (
                ("completed", "recovery_continuation_completed"),
                ("interrupted", "recovery_continuation_interrupted"),
            ):
                count = self.journal._db.execute(
                    "SELECT COUNT(*) FROM events WHERE kind=? AND reference=?",
                    (kind, c.action_id),
                ).fetchone()[0]
                if count != int(c.phase == phase):
                    raise ResumeError(
                        "continuation outcome conflicts with committed events"
                    )
            entry = entries.get(c.action_id)
            known = (
                entry is not None
                and entry.acknowledgement is not None
                and entry.acknowledgement.status != "uncertain"
            )
            settled = known or c.action_id in resolved
            if c.phase == "completed" and not settled:
                raise ResumeError(
                    "completed continuation has no ACK or activated resolution"
                )
            if c.phase == "reserved" and settled:
                raise ResumeError("settled continuation still claims a reservation")
            if c.phase == "interrupted" and entry is not None:
                raise ResumeError(
                    "interrupted preparation unexpectedly has input evidence"
                )

    def _validate_continuation_chain(
        self, state: RecoveryState, activated: dict[str, Resolution]
    ) -> None:
        """Replay committed transitions, including each uncharged successor.

        Individual charged records cannot prove that the final owed plan survived.
        Compare the entire ordered history; never repair it by inventing authority.
        """
        expected: list[Continuation] = []
        pending: int | None = None
        retries = 0
        for kind, reference in self.journal._db.execute(
            "SELECT kind,reference FROM events WHERE kind IN ('recovery_activated', 'recovery_retry', 'recovery_continuation_interrupted', 'recovery_continuation_completed', 'recovery_continuation_satisfied') ORDER BY seq"
        ):
            if not isinstance(reference, str) or not reference:
                raise ResumeError("continuation transition has no reference")
            if kind == "recovery_activated":
                resolution = activated.get(reference)
                if resolution is None:
                    raise ResumeError(
                        "continuation activation has no active resolution"
                    )
                if resolution.kind == "safe_retry":
                    if pending is not None:
                        raise ResumeError(
                            "continuation activation overlaps an owed plan"
                        )
                    pending = len(expected)
                    expected.append(Continuation(resolution_id=reference))
                continue
            if pending is None:
                raise ResumeError("continuation transition has no outstanding plan")
            current = expected[pending]
            if kind == "recovery_retry":
                if current.phase != "owed":
                    raise ResumeError(
                        "continuation reservation has no owed predecessor"
                    )
                retries += 1
                expected[pending] = current.model_copy(
                    update={
                        "phase": "reserved",
                        "action_id": reference,
                        "retry_number": retries,
                    }
                )
            elif kind == "recovery_continuation_satisfied":
                if current.phase != "owed" or current.resolution_id != reference:
                    raise ResumeError(
                        "continuation satisfaction conflicts with owed plan"
                    )
                expected[pending] = current.model_copy(update={"phase": "completed"})
                pending = None
            else:
                if current.phase != "reserved" or current.action_id != reference:
                    raise ResumeError("continuation outcome conflicts with reservation")
                if kind == "recovery_continuation_interrupted":
                    expected[pending] = current.model_copy(
                        update={"phase": "interrupted"}
                    )
                    pending = len(expected)
                    expected.append(Continuation(resolution_id=current.resolution_id))
                else:
                    expected[pending] = current.model_copy(
                        update={"phase": "completed"}
                    )
                    pending = None
        if tuple(expected) != state.continuations or retries != state.retries:
            raise ResumeError("continuation chain is incomplete or out of order")
