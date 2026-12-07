"""Evaluator-only deterministic fault schedules, hooks and actual-event evidence.

Never pass this module's records/handles to a planner. Only the ordinary backend
and AgentTask projection cross that boundary. This is not a recovery policy.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from collider_kvm.contracts import Action, CoordinateTransform, FaultConfiguration
from collider_kvm.contracts.actions import ActionKind
from collider_kvm.contracts.base import ContractModel, NonEmptyStr
from collider_kvm.simulator.harness import _validate_geometry, open_simulator
from collider_kvm.simulator.session import BrowserSession
from collider_kvm.simulator.tasks import TaskEpisode, TaskSpec, open_task

FaultPhase = Literal["before_apply", "after_apply", "before_observe"]
FaultKind = Literal[
    "transport_failure",
    "disconnect",
    "auth_expiry",
    "latency",
    "stale_frame",
    "resolution",
    "drop_key_release",
    "controller_crash",
]


class FaultRecord(ContractModel):
    version: Literal[1] = 1

    @field_validator("version", mode="before")
    @classmethod
    def strict_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("unsupported fault record version")
        return value


class FaultEvent(FaultRecord):
    event_id: NonEmptyStr
    kind: FaultKind
    phase: FaultPhase
    occurrence: int = Field(ge=1, le=10_000)
    operation: ActionKind | None = None
    delay_seconds: float = Field(default=0.0, ge=0, le=2)
    geometry: CoordinateTransform | None = None

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if (self.kind == "latency") != (self.delay_seconds > 0):
            raise ValueError("only latency requires a positive delay")
        if (self.kind == "resolution") != (self.geometry is not None):
            raise ValueError("only resolution requires geometry")
        if self.geometry is not None:
            _validate_geometry(self.geometry)
        if self.kind in {"stale_frame", "resolution"}:
            if self.phase != "before_observe" or self.operation is not None:
                raise ValueError("video faults require an observation trigger")
        elif self.phase == "before_observe":
            if self.kind != "latency" or self.operation is not None:
                raise ValueError("this fault requires a dispatch trigger")
        if self.kind == "stale_frame" and self.occurrence < 2:
            raise ValueError("stale video requires an earlier captured frame")
        if self.kind == "drop_key_release" and (
            self.phase != "before_apply" or self.operation != "key_press"
        ):
            raise ValueError("dropped release requires before-apply key_press")
        return self


class FaultSchedule(FaultRecord):
    profile_ref: NonEmptyStr = "simulator-faults-v1/custom"
    seed: int = Field(ge=0, le=0xFFFFFFFF)
    events: tuple[FaultEvent, ...] = Field(max_length=100)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({event.event_id for event in self.events}) != len(self.events):
            raise ValueError("fault event IDs must be unique")
        keys = [(e.phase, e.occurrence, e.operation) for e in self.events]
        if len(set(keys)) != len(keys):
            raise ValueError("one fault per logical trigger; split ambiguous overlaps")
        # A wildcard and operation-filtered event can coincide. Reject this
        # configuration rather than let declaration order decide which fires.
        for event in self.events:
            if event.operation is not None and any(
                e.phase == event.phase and e.operation is None for e in self.events
            ):
                raise ValueError("overlapping wildcard/operation fault triggers")
        return self


def seeded_schedule(
    seed: int,
    *,
    kind: Literal[
        "transport_failure", "disconnect", "auth_expiry", "latency", "controller_crash"
    ] = "transport_failure",
) -> FaultSchedule:
    """Versioned profile: bit0 chooses boundary, next bits choose send ordinal.

    No random generator, wall clock, status query or grade call selects a trigger.
    Explicit custom schedules cover video/geometry/key-release combinations.
    """
    if (
        isinstance(seed, bool)
        or not isinstance(seed, int)
        or not 0 <= seed <= 0xFFFFFFFF
    ):
        raise ValueError("fault seed must be uint32")
    return FaultSchedule(
        seed=seed,
        profile_ref=f"simulator-faults-v1/{kind}",
        events=(
            FaultEvent(
                event_id="seeded-event",
                kind=kind,
                phase="after_apply" if seed & 1 else "before_apply",
                occurrence=1 + ((seed >> 1) % 3),
                delay_seconds=0.05 if kind == "latency" else 0.0,
            ),
        ),
    )


class FaultTrace(FaultRecord):
    """Private actual-event evidence, never an action acknowledgement."""

    sequence: int = Field(ge=1)
    event_id: NonEmptyStr
    kind: FaultKind
    phase: FaultPhase
    occurrence: int = Field(ge=1)
    action_id: str | None
    operation: ActionKind | None
    outcome: Literal["completed", "armed", "failed", "cancelled"]
    dispatch_evidence: Literal[
        "not_dispatched", "dispatch_completed", "not_applicable", "unknown"
    ]
    target_state_json: str | None
    metadata_status: Literal["available", "unavailable", "cancelled"] = "unavailable"
    error_kind: str | None = None
    controller_pid: int | None = None
    controller_returncode: int | None = None


class FaultReport(FaultRecord):
    schedule: FaultSchedule
    traces: tuple[FaultTrace, ...]
    pending: tuple[str, ...]
    planned: int
    attempted: int
    completed: int


class FaultEngine:
    """One run's private scheduler; all phase calls hold the target lock."""

    def __init__(self, session: BrowserSession, schedule: FaultSchedule) -> None:
        self.session = session
        self.schedule = FaultSchedule.model_validate(schedule)
        self.traces: list[FaultTrace] = []
        self._counts: dict[tuple[FaultPhase, ActionKind | None], int] = {}
        self._fired: set[str] = set()
        self.entered = {event.event_id: asyncio.Event() for event in schedule.events}
        self._recoverable_outage = False
        self._auth_expired = False
        self.drop_release = False
        self._drop_trace: int | None = None
        self.controller: asyncio.subprocess.Process | None = None
        self._controller_lock = asyncio.Lock()

    @property
    def pending(self) -> tuple[str, ...]:
        return tuple(
            e.event_id for e in self.schedule.events if e.event_id not in self._fired
        )

    def report(self) -> FaultReport:
        """Snapshot actual delivery separately from merely planned/armed faults."""
        return FaultReport(
            schedule=self.schedule,
            traces=tuple(self.traces),
            pending=self.pending,
            planned=len(self.schedule.events),
            attempted=len(self.traces),
            completed=sum(trace.outcome == "completed" for trace in self.traces),
        )

    async def _truth(self) -> str | None:
        if self.session._page is None or self.session._page.is_closed():
            return None
        try:
            async with asyncio.timeout(1.0):
                value: str = await asyncio.shield(
                    self.session.native.start(
                        self.session.page.evaluate(
                            "() => JSON.stringify(window.fixture.state())"
                        )
                    )
                )
                # Ensure a structured snapshot, not an arbitrary object repr.
                json.loads(value)
                return value
        except Exception:
            return None

    async def phase(self, phase: FaultPhase, action: Action | None = None) -> None:
        operation = action.operation.kind if action is not None else None
        for key in {(phase, None), (phase, operation)}:
            self._counts[key] = self._counts.get(key, 0) + 1
        for event in self.schedule.events:
            if event.event_id in self._fired or event.phase != phase:
                continue
            if event.operation is not None and event.operation != operation:
                continue
            count = self._counts[(phase, event.operation)]
            if count != event.occurrence:
                continue
            # A trigger is consumed once even if injection fails/cancels; traces
            # distinguish that result from a successfully delivered fault.
            self._fired.add(event.event_id)
            self.entered[event.event_id].set()
            outcome: Literal["completed", "armed", "failed", "cancelled"] = "completed"
            pid = self.controller.pid if self.controller is not None else None
            interrupt = False
            error_kind = None
            try:
                if event.kind == "latency":
                    await asyncio.sleep(event.delay_seconds)
                elif event.kind == "stale_frame":
                    if self.session._last_native_png is None:
                        raise RuntimeError(
                            "stale frame has no earlier successful capture"
                        )
                    self.session._next_native_png = self.session._last_native_png
                elif event.kind == "resolution":
                    assert event.geometry is not None
                    pending_resize = self.session.native.start(
                        self._resize(event.geometry)
                    )
                    try:
                        await asyncio.shield(pending_resize)
                    except BaseException:
                        self.session.connected = False
                        self.session.observation = None
                        raise
                elif event.kind == "drop_key_release":
                    self.drop_release = True
                    self._drop_trace = len(self.traces)
                    outcome = "armed"
                else:
                    if event.kind == "controller_crash":
                        if (
                            self.controller is None
                            or self.controller.returncode is not None
                        ):
                            raise RuntimeError(
                                "controller crash requires a live controller"
                            )
                        self.controller.kill()
                        await self.controller.wait()
                    if event.kind in {"disconnect", "auth_expiry", "controller_crash"}:
                        self.session.connected = False
                        self.session.observation = None
                        self._recoverable_outage = True
                        self._auth_expired = event.kind == "auth_expiry"
                    interrupt = True
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception as error:
                outcome = "failed"
                error_kind = type(error).__name__
                raise OSError("simulator transport unavailable") from error
            finally:
                index = len(self.traces)
                self.traces.append(
                    FaultTrace(
                        sequence=index + 1,
                        event_id=event.event_id,
                        kind=event.kind,
                        phase=phase,
                        occurrence=count,
                        action_id=action.action_id if action else None,
                        operation=operation,
                        outcome=outcome,
                        dispatch_evidence=(
                            "not_applicable"
                            if action is None
                            else "not_dispatched"
                            if phase == "before_apply"
                            else "dispatch_completed"
                        ),
                        target_state_json=None,
                        error_kind=error_kind,
                        controller_pid=pid,
                        controller_returncode=self.controller.returncode
                        if self.controller
                        else None,
                    )
                )
                try:
                    truth = await self._truth()
                except asyncio.CancelledError:
                    updates: dict[str, object] = {"metadata_status": "cancelled"}
                    if outcome == "armed":
                        updates["outcome"] = "cancelled"
                        self.drop_release = False
                        self._drop_trace = None
                    self.traces[index] = self.traces[index].model_copy(update=updates)
                    raise
                else:
                    self.traces[index] = self.traces[index].model_copy(
                        update={
                            "target_state_json": truth,
                            "metadata_status": "available"
                            if truth is not None
                            else "unavailable",
                        }
                    )
            if interrupt:
                raise OSError("simulator transport unavailable")

    async def _resize(self, geometry: CoordinateTransform) -> None:
        await self.session.page.set_viewport_size(
            {"width": geometry.native.width, "height": geometry.native.height}
        )
        self.session.geometry = geometry
        self.session.observation = None

    async def release_dropped(
        self,
        *,
        outcome: Literal["completed", "failed", "cancelled"] = "completed",
        stopped: asyncio.Event | None = None,
    ) -> None:
        # Native keydown completed while keyup was deliberately omitted.
        index, self._drop_trace = self._drop_trace, None
        self.drop_release = False
        if index is None:
            raise RuntimeError("no armed key-release event")
        self.traces[index] = self.traces[index].model_copy(
            update={
                "outcome": outcome,
                "dispatch_evidence": "dispatch_completed"
                if outcome == "completed"
                else "unknown",
                "target_state_json": None,
                "metadata_status": "unavailable",
            }
        )
        metadata = asyncio.create_task(self._truth())
        stopper = asyncio.create_task(stopped.wait()) if stopped is not None else None
        try:
            if stopper is not None:
                await asyncio.wait(
                    (metadata, stopper), return_when=asyncio.FIRST_COMPLETED
                )
                if stopper.done() and not metadata.done():
                    metadata.cancel()
                    await asyncio.gather(metadata, return_exceptions=True)
                    self.traces[index] = self.traces[index].model_copy(
                        update={"metadata_status": "cancelled"}
                    )
                    return
            truth = await metadata
        except asyncio.CancelledError:
            metadata.cancel()
            await asyncio.gather(metadata, return_exceptions=True)
            self.traces[index] = self.traces[index].model_copy(
                update={"metadata_status": "cancelled"}
            )
            raise
        finally:
            if stopper is not None:
                stopper.cancel()
                await asyncio.gather(stopper, return_exceptions=True)
        self.traces[index] = self.traces[index].model_copy(
            update={
                "target_state_json": truth,
                "metadata_status": "available" if truth is not None else "unavailable",
            }
        )

    async def reconnect(self, *, refresh_auth: bool = False) -> None:
        async with self.session.lock:
            if not self._recoverable_outage:
                raise ConnectionError("no recoverable injected outage")
            if self._auth_expired and not refresh_auth:
                raise ConnectionError("simulator connection unavailable")
            if (
                self.session.recovery_requires_reset
                or self.session.closed
                or self.session.browser is None
                or not self.session.browser.is_connected()
                or self.session.page.is_closed()
            ):
                raise ConnectionError("simulator target unavailable")
            self.session.observation = None
            await self.session.reconnect_inputs()
            self.session.generation += 1
            self.session.connected = True
            self._recoverable_outage = False
            self._auth_expired = False


class FaultHarness:
    """Evaluator-only composition; pass only backend and agent_task to a policy."""

    def __init__(
        self,
        owner: object,
        session: BrowserSession,
        engine: FaultEngine,
        episode: TaskEpisode | None = None,
    ) -> None:
        from collider_kvm.backends.simulator import SimulatorBackend

        self._owner = owner
        self._session = session
        self.engine = engine
        self.episode = episode
        self.backend = SimulatorBackend(session)

    async def snapshot_json(self) -> str:
        async with self._session.lock:
            value = await self.engine._truth()
            if value is None:
                raise ConnectionError("private target state unavailable")
            return value

    async def reconnect(self, *, refresh_auth: bool = False) -> None:
        await self.engine.reconnect(refresh_auth=refresh_auth)


@asynccontextmanager
async def open_fault_simulator(
    schedule: FaultSchedule, *, spec: TaskSpec | None = None
) -> AsyncIterator[FaultHarness]:
    schedule = FaultSchedule.model_validate(schedule)
    if spec is None:
        async with open_simulator(seed=schedule.seed) as target:
            engine = FaultEngine(target._session, schedule)
            target._session._faults = engine
            yield FaultHarness(target, target._session, engine)
    else:
        async with open_task(spec) as episode:
            engine = FaultEngine(episode._session, schedule)
            episode._session._faults = engine
            yield FaultHarness(episode, episode._session, engine, episode)


def fault_manifest(episode: TaskEpisode, schedule: FaultSchedule) -> str:
    """Private run manifest JSON; its AgentTask projection remains unchanged."""
    schedule = FaultSchedule.model_validate(schedule)
    return episode.manifest.model_copy(
        update={
            "faults": FaultConfiguration(
                mode="profile",
                profile_ref=schedule.profile_ref,
                seed=schedule.seed,
            )
        }
    ).model_dump_json()
