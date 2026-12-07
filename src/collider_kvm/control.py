"""Trusted host control and same-user, host-local unresolved-input evidence.

Never give these objects to a model. This is an application trust boundary, not
authentication of arbitrary Python callers or a distributed device lease.
"""

import asyncio
import hashlib
import json
import os
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from collider_kvm.contracts import Action, Backend, CoordinateTransform
from collider_kvm.journal.models import AgentPauseBinding, PendingActionError
from collider_kvm.journal.ownership import LocalOwner, host_root

if TYPE_CHECKING:
    from collider_kvm.runtime import PreparedStep

CONTROL_POLL_SECONDS = 0.02


class ControlError(RuntimeError):
    """The trusted operator has not authorized this dispatch."""


class TargetQuarantinedError(PendingActionError):
    """An earlier command on this target still requires explicit resolution."""


class ApprovalRequired(ControlError):
    """Concrete prepared operation for trusted host inspection, never authority."""

    def __init__(self, action: Action, geometry: CoordinateTransform) -> None:
        self.action = action
        self.geometry = geometry
        self.prepared: PreparedStep | None = None
        super().__init__("operation requires scoped trusted operator approval")


class TargetLedger:
    """Persistent marker precedes intent/I/O; closing a lease never clears it.

    One SQLite file per opaque target identity; independent of run/database/cwd.
    Events retain original intents, ACKs and explicit resolutions. A marker is
    deliberately conservative across the two independent SQLite transactions.
    """

    def __init__(self, target_id: str, *, _fresh_synthetic: bool = False) -> None:
        self.target_id = target_id
        name = hashlib.sha256(target_id.encode()).hexdigest() + ".target.sqlite3"
        self.path = host_root() / name
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ControlError("unsupported target ledger version")
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if (version == 0 and tables) or (
                version == 1 and tables != {"target", "events"}
            ):
                raise ControlError(
                    "foreign/incomplete target ledger; no repair applied"
                )
            db.execute(
                "CREATE TABLE IF NOT EXISTS target (id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL, mode TEXT NOT NULL, epoch INTEGER NOT NULL, marker TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, evidence TEXT NOT NULL)"
            )
            # An unknown pre-existing physical target cannot prove that old
            # journals in arbitrary directories contain no unresolved input.
            # Only a newly created synthetic incarnation can bootstrap cleanly.
            inserted = db.execute(
                "INSERT OR IGNORE INTO target VALUES (1,?,?,0,?)",
                (
                    target_id,
                    "running" if _fresh_synthetic else "paused",
                    None if _fresh_synthetic else f"bootstrap:{uuid4().hex}",
                ),
            ).rowcount
            if inserted:
                self._event(db, "bootstrap", {"fresh_synthetic": _fresh_synthetic})
            if db.execute("SELECT identity FROM target").fetchone()[0] != target_id:
                raise ControlError("target ledger identity mismatch")
            db.execute("PRAGMA user_version=1")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None, timeout=1)
        try:
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise ControlError("target ledger durability unavailable")
            db.execute("PRAGMA synchronous=EXTRA")
            if db.execute("PRAGMA synchronous").fetchone()[0] != 3:
                raise ControlError("target ledger durability unavailable")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    @staticmethod
    def _event(db: sqlite3.Connection, kind: str, evidence: object) -> None:
        db.execute(
            "INSERT INTO events(kind,evidence) VALUES (?,?)",
            (kind, json.dumps(evidence, sort_keys=True)),
        )

    def state(self) -> tuple[str, int, str | None]:
        with self._transaction() as db:
            mode, epoch, marker = db.execute(
                "SELECT mode,epoch,marker FROM target"
            ).fetchone()
            return str(mode), int(epoch), marker

    def ready(self) -> int:
        mode, epoch, marker = self.state()
        if marker is not None:
            raise TargetQuarantinedError(
                "target has unresolved input; trusted resolution required"
            )
        if mode != "running":
            raise ControlError(f"operator control is {mode}")
        return epoch

    def stop(self, mode: Literal["paused", "cancelled", "takeover", "running"]) -> None:
        with self._transaction() as db:
            db.execute("UPDATE target SET mode=?,epoch=epoch+1", (mode,))
            self._event(db, "control", {"mode": mode})

    def invalidate_phase(self, *, phase: str, resource: str) -> None:
        """Invalidate scopes without ever copying/overwriting the current mode."""
        with self._transaction() as db:
            db.execute("UPDATE target SET epoch=epoch+1")
            self._event(db, "phase", {"phase": phase, "resource": resource})

    def check_epoch(self, epoch: int) -> None:
        if self.ready() != epoch:
            raise ControlError("operator context changed since step preparation")

    @contextmanager
    def controlled(
        self, expected_epoch: int | None = None
    ) -> Iterator[tuple[int, str | None]]:
        """Guard short metadata only; never await provider/native work here."""
        with self._transaction() as db:
            mode, epoch, marker = db.execute(
                "SELECT mode,epoch,marker FROM target"
            ).fetchone()
            if mode != "running" or (
                expected_epoch is not None and epoch != expected_epoch
            ):
                raise ControlError(
                    "target control changed or is not ready for admission"
                )
            yield int(epoch), marker

    @contextmanager
    def admitting(self, expected_epoch: int | None = None) -> Iterator[int]:
        with self.controlled(expected_epoch) as (epoch, marker):
            if marker is not None:
                raise ControlError("target has unresolved input")
            yield epoch

    @staticmethod
    def _intent(db: sqlite3.Connection, marker: str) -> tuple[Action, str, int | None]:
        matches = [
            json.loads(row[0])
            for row in db.execute("SELECT evidence FROM events WHERE kind='intent'")
            if json.loads(row[0]).get("token") == marker
        ]
        if len(matches) != 1:
            raise ControlError("pause has no unique immutable target intent")
        value = matches[0]
        epoch = value.get("epoch")
        if epoch is not None and type(epoch) is not int:
            raise ControlError("invalid claim epoch")
        return (
            Action.model_validate_json(json.dumps(value["action"])),
            str(value["provenance"]),
            epoch,
        )

    def pause_intent(self, marker: str) -> tuple[Action, str, int | None]:
        with self._transaction() as db:
            return self._intent(db, marker)

    def agent_pause(
        self, token: str, *, epoch: int, scope: AgentPauseBinding | None
    ) -> int:
        """Stop promptly, even if attribution cannot support later agent resume."""
        with self._transaction() as db:
            mode, current, marker = db.execute(
                "SELECT mode,epoch,marker FROM target"
            ).fetchone()
            if mode != "running" or current != epoch:
                raise ControlError("host control is already stopped or changed")
            if scope is not None:
                if scope.target_id != self.target_id or marker != scope.marker:
                    raise ControlError("target marker changed before pause")
                if marker is not None:
                    action, _, claim_epoch = self._intent(db, marker)
                    if action != scope.action or claim_epoch != scope.claim_epoch:
                        raise ControlError("pause intent changed")
            db.execute("UPDATE target SET mode='paused',epoch=epoch+1")
            self._event(
                db,
                "agent_pause",
                {
                    "token": token,
                    "epoch": epoch + 1,
                    "scope": scope.model_dump(mode="json") if scope else None,
                },
            )
            return int(epoch + 1)

    def resume_agent_pause(
        self, *, token: str, epoch: int, scope: AgentPauseBinding, marker: str | None
    ) -> int:
        """Redeem exact own-stop provenance; retain quarantine for reconciliation."""
        scope = AgentPauseBinding.model_validate(scope)
        with self._transaction() as db:
            state = db.execute("SELECT mode,epoch,marker FROM target").fetchone()
            event = db.execute(
                "SELECT kind,evidence,seq FROM events WHERE kind IN ('control','phase','agent_pause','agent_resumed') ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            expected = {
                "token": token,
                "epoch": epoch,
                "scope": scope.model_dump(mode="json"),
            }
            resumed = dict(expected, retained_marker=marker)
            already = (
                tuple(state) == ("running", epoch + 1, marker)
                and event is not None
                and event[0] == "agent_resumed"
                and json.loads(event[1]) == resumed
                and not db.execute(
                    "SELECT 1 FROM events WHERE seq>? AND kind='intent'", (event[2],)
                ).fetchone()
            )
            if not already and (
                tuple(state) != ("paused", epoch, marker)
                or event is None
                or event[0] != "agent_pause"
                or json.loads(event[1]) != expected
            ):
                raise ControlError("generic resume cannot clear unrelated host control")
            if scope.target_id != self.target_id or (
                marker is not None and marker != scope.marker
            ):
                raise ControlError("pause belongs to another target/intent")
            if scope.marker is not None:
                action, provenance, claim_epoch = self._intent(db, scope.marker)
                if (
                    action != scope.action
                    or action.run_id != scope.run_id
                    or action.target_id != scope.target_id
                    or provenance != scope.journal
                    or claim_epoch != scope.claim_epoch
                    or claim_epoch is None
                    or claim_epoch >= epoch
                ):
                    raise ControlError("pause intent is not attributable to this job")
            if not already:
                db.execute("UPDATE target SET mode='running',epoch=epoch+1")
                self._event(db, "agent_resumed", resumed)
            return epoch + 1  # Exact committed/repaired authority, never a later read.

    def claim(self, action: Action, *, epoch: int, provenance: str) -> str:
        token = uuid4().hex
        with self._transaction() as db:
            mode, current, marker = db.execute(
                "SELECT mode,epoch,marker FROM target"
            ).fetchone()
            if marker is not None:
                raise TargetQuarantinedError("target has unresolved input")
            if mode != "running" or current != epoch:
                raise ControlError("operator context changed before dispatch")
            db.execute("UPDATE target SET marker=?", (token,))
            self._event(
                db,
                "intent",
                {
                    "token": token,
                    "action": action.model_dump(mode="json"),
                    "provenance": provenance,
                    "epoch": epoch,
                },
            )
        return token

    def finish(self, token: str, *, evidence: str, known: bool, idle: bool) -> None:
        with self._transaction() as db:
            if db.execute("SELECT marker FROM target").fetchone()[0] != token:
                raise ControlError("dispatch marker changed")
            self._event(
                db, "result", {"token": token, "evidence": evidence, "idle": idle}
            )
            if known and idle:
                db.execute("UPDATE target SET marker=NULL")

    def command(self, token: str) -> tuple[Action, str]:
        """Inspect immutable host intent, never give it or provenance to a model."""
        with self._transaction() as db:
            matches = []
            for row in db.execute("SELECT evidence FROM events WHERE kind='intent'"):
                value = json.loads(row[0])
                if value.get("token") == token:
                    matches.append(value)
            if len(matches) != 1:
                raise ControlError("target marker has no unique immutable command")
            return Action.model_validate_json(json.dumps(matches[0]["action"])), str(
                matches[0]["provenance"]
            )

    def reconciliation_matches(
        self, *, resolution_id: str, digest: str, token: str
    ) -> bool:
        with self._transaction() as db:
            proofs = [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT evidence FROM events WHERE kind='recovery_resolution'"
                )
            ]
            relevant = [
                p
                for p in proofs
                if p.get("resolution_id") == resolution_id or p.get("token") == token
            ]
            return relevant == [
                {"resolution_id": resolution_id, "digest": digest, "token": token}
            ]

    def commit_reconciliation(
        self,
        *,
        token: str,
        action: Action,
        provenance: str,
        resolution_id: str,
        digest: str,
        epoch: int,
    ) -> None:
        if self.command(token) != (action, provenance):
            raise ControlError("reconciliation conflicts with target intent")
        with self._transaction() as db:
            mode, current, marker = db.execute(
                "SELECT mode,epoch,marker FROM target"
            ).fetchone()
            if (mode, current, marker) != ("running", epoch, token):
                raise ControlError(
                    "operator control or target marker changed during reconciliation"
                )
            self._event(
                db,
                "recovery_resolution",
                {"resolution_id": resolution_id, "digest": digest, "token": token},
            )
            db.execute("UPDATE target SET marker=NULL")

    def resolve(self, *, expected_token: str, reason: str) -> None:
        if not reason.strip():
            raise ValueError("resolution requires an operator evidence/reason")
        with self._transaction() as db:
            mode, marker = db.execute("SELECT mode,marker FROM target").fetchone()
            if mode == "running" or marker != expected_token:
                raise ControlError(
                    "pause and inspect the exact unresolved marker first"
                )
            self._event(db, "operator_resolution", {"token": marker, "reason": reason})
            db.execute("UPDATE target SET marker=NULL,epoch=epoch+1")


async def input_idle(backend: Backend) -> bool:
    """Trusted adapters attest native completion plus release, not target success."""
    check = getattr(backend, "_input_idle", None)
    return check is not None and await check() is True


@dataclass(frozen=True)
class _Scope:
    action: str
    geometry: str
    phase: str
    resource: str
    epoch: int


class OperatorContext:
    """Host-declared phase and single-use exact-operation grants.

    Unknown phases deny. A host must positively classify a phase as safe or
    supply a destructive approval. Model risk=low never classifies a GUI step.
    Scope/resource text is host configuration, never read from task/image/model.
    """

    def __init__(
        self, *, target_id: str, phase: str, resource: str, nondestructive: bool = False
    ) -> None:
        if not target_id or not phase or not resource:
            raise ValueError("operator context requires target, phase and resource")
        self.target_id = target_id
        self._phase = phase
        self._resource = resource
        self._nondestructive = nondestructive
        self.ledger = TargetLedger(target_id)
        self._grants: set[_Scope] = set()

    def set_phase(
        self, *, phase: str, resource: str, nondestructive: bool = False
    ) -> None:
        if not phase or not resource:
            raise ValueError("phase/resource must be explicit")
        self.ledger.invalidate_phase(phase=phase, resource=resource)
        self._phase, self._resource, self._nondestructive = (
            phase,
            resource,
            nondestructive,
        )
        self._grants.clear()

    def _scope(
        self, action: Action, geometry: CoordinateTransform, *, epoch: int | None = None
    ) -> _Scope:
        if action.target_id != self.target_id:
            raise ControlError("operator context belongs to another target")
        current = self.ledger.ready()
        if epoch is not None and epoch != current:
            raise ControlError("operator context changed since step preparation")
        return _Scope(
            action.model_dump_json(),
            geometry.model_dump_json(),
            self._phase,
            self._resource,
            current,
        )

    def approve(self, action: Action, *, geometry: CoordinateTransform) -> None:
        """Trusted host approval of this exact prepared operation, once."""
        self._grants.add(self._scope(Action.model_validate(action), geometry))

    def authorize(
        self, action: Action, *, geometry: CoordinateTransform, epoch: int
    ) -> None:
        scope = self._scope(action, geometry, epoch=epoch)
        if not self._nondestructive or action.risk == "consequential":
            if scope not in self._grants:
                raise ApprovalRequired(action, geometry)
            self._grants.remove(scope)

    def pause(self) -> None:
        self.ledger.stop("paused")

    def cancel(self) -> None:
        self.ledger.stop("cancelled")

    def takeover(self) -> None:
        self.ledger.stop("takeover")

    def resume(self) -> None:
        """Host resume never resolves uncertain input or grants approval."""
        self._grants.clear()
        self.ledger.stop("running")

    def recovery_scope(self) -> str:
        """Trusted phase/resource declaration; never inferred from screen text."""
        return json.dumps(
            {
                "target": self.target_id,
                "phase": self._phase,
                "resource": self._resource,
                "nondestructive": self._nondestructive,
            },
            sort_keys=True,
        )

    def permits_automatic_recovery(self, action: Action) -> bool:
        return (
            self._nondestructive
            and action.target_id == self.target_id
            and action.risk != "consequential"
        )

    async def resolve(
        self, backend: Backend, *, expected_token: str, reason: str
    ) -> None:
        """Explicit resolution after native settlement; old journal is unchanged."""
        with LocalOwner(run_id=f"operator:{uuid4().hex}", target_id=self.target_id):
            if (
                await backend.status()
            ).target_id != self.target_id or not await input_idle(backend):
                raise ControlError(
                    "target still has native commands/held input or lacks settlement evidence"
                )
            self.ledger.resolve(expected_token=expected_token, reason=reason)

    @asynccontextmanager
    async def watching(
        self, *, expected_epoch: int | None = None, recovery_marker: str | None = None
    ) -> AsyncIterator[int]:
        """Observe explicit host stops, never elapsed input age or screen text."""
        if recovery_marker is None:
            epoch = self.ledger.ready()
        else:
            mode, epoch, marker = self.ledger.state()
            if mode != "running" or marker != recovery_marker:
                raise ControlError("operator control or recovery marker changed")
        if expected_epoch is not None and expected_epoch != epoch:
            raise ControlError("operator context changed since step preparation")
        runner = asyncio.current_task()
        assert runner is not None

        async def monitor() -> None:
            while True:
                await asyncio.sleep(CONTROL_POLL_SECONDS)
                try:
                    mode, current, _ = self.ledger.state()
                except Exception:
                    runner.cancel("trusted operator control unavailable")
                    return
                if mode != "running" or current != epoch:
                    runner.cancel("trusted operator interrupted execution")
                    return

        watcher = asyncio.create_task(monitor())
        try:
            yield epoch
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
