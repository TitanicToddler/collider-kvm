"""Evaluator-owned browser tasks and independent, private state oracles.

Only ``TaskEpisode.backend`` and ``TaskEpisode.agent_task()`` belong at the
planner boundary. Catalog configuration, snapshots, lifecycle service, and
grades stay with the evaluator. These records deliberately do not change the
foundation fixture's ``SavedSimulatorState`` format.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from time import monotonic
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from collider_kvm.contracts import (
    AgentTask,
    CoordinateTransform,
    FaultConfiguration,
    TaskBudgets,
    TaskManifest,
)
from collider_kvm.simulator.harness import _validate_geometry
from collider_kvm.simulator.session import BrowserSession, default_geometry
from collider_kvm.simulator.state import PointerState, Seed

TaskKind = Literal["persist-setting", "setup-wizard", "boot-entry", "synthetic-install"]
TaskVariant = Literal["dev-classic", "heldout-console"]
TaskScreen = Literal[
    "setting",
    "wizard-profile",
    "wizard-options",
    "wizard-review",
    "wizard-complete",
    "boot-menu",
    "boot-installer",
    "boot-local",
    "install-disk",
    "install-review",
    "install-complete",
    "install-booted",
]
Profile = Literal["standard", "secure"]
Installer = Literal["installer-a", "installer-b"]
Disk = Literal["disk-a", "disk-b"]
SafeInteger = Annotated[int, Field(ge=0, le=2**53 - 1)]

TASK_KINDS: tuple[TaskKind, ...] = (
    "persist-setting",
    "setup-wizard",
    "boot-entry",
    "synthetic-install",
)
TASK_VARIANTS: tuple[TaskVariant, ...] = ("dev-classic", "heldout-console")


class _TaskRecord(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        allow_inf_nan=False,
    )

    @field_validator("version", mode="before", check_fields=False)
    @classmethod
    def version_is_an_integer(cls, value: object) -> object:
        # Literal integers alone accept bool/float despite strict model mode.
        if type(value) is not int:
            raise ValueError("task record version must be an integer")
        return value


class TaskFixtureConfig(_TaskRecord):
    """Private fixture configuration. Never serialize this into a model prompt."""

    version: Literal[2] = 2
    kind: TaskKind
    seed: Seed
    variant: TaskVariant
    target_enabled: bool
    target_profile: Profile
    target_boot: Installer
    target_disk: Disk
    initial_enabled: bool
    reverse_choices: bool


class TaskSnapshot(_TaskRecord):
    """Private task fixture v2 state, separate from foundation snapshot v1.

    Milestones are written by the target application's actual UI transitions.
    Reboot increments ``boots`` and reloads persisted target state; it does not
    synthesize completion from a model's statement or an HID acknowledgement.
    """

    version: Literal[2] = 2
    kind: TaskKind
    seed: Seed
    variant: TaskVariant
    boots: SafeInteger
    screen: TaskScreen
    reboot_requested: bool
    draft_enabled: bool
    saved_enabled: bool
    setting_saved: bool
    setting_saved_boot: SafeInteger | None
    profile: Profile | None
    consent: bool
    wizard_reviewed: bool
    wizard_finished: bool
    boot_choice: Literal["installer-a", "installer-b", "local"] | None
    boot_destination: Literal["installer", "local"] | None
    disk_choice: Disk | None
    installation_confirmed: bool
    installation_written: bool
    installation_written_boot: SafeInteger | None
    installation_booted: bool
    validation_errors: SafeInteger
    last_pointer: PointerState | None
    last_key: Literal["ENTER", "SPACE", "ESC", "TAB"] | None


class TaskGrade(_TaskRecord):
    """Private verdict; infrastructure errors are raised, never converted here."""

    version: Literal[2] = 2
    status: Literal["in_progress", "succeeded", "failed", "timed_out"]
    reason: str = Field(min_length=1)


def _fixture_config(
    kind: TaskKind, seed: int, variant: TaskVariant
) -> TaskFixtureConfig:
    # Separate seed components prevent the requested choice from determining
    # either its on-screen position or whether the setting needs a toggle.
    # uint32 validation still belongs to the strict record below.
    return TaskFixtureConfig(
        kind=kind,
        seed=seed,
        variant=variant,
        target_enabled=seed % 2 == 0,
        target_profile="secure" if seed % 2 else "standard",
        target_boot="installer-b" if seed % 2 else "installer-a",
        target_disk="disk-b" if seed % 2 else "disk-a",
        initial_enabled=bool((seed >> 2) & 1),
        reverse_choices=bool((seed >> 1) & 1) != (variant == "heldout-console"),
    )


def _manifest(config: TaskFixtureConfig) -> TaskManifest:
    heldout = config.variant == "heldout-console"
    setting = "Network console" if heldout else "Remote management"
    profiles = (
        {"standard": "Everyday profile", "secure": "Protected profile"}
        if heldout
        else {"standard": "Balanced setup", "secure": "Restricted setup"}
    )
    installers = (
        {"installer-a": "Setup media · north", "installer-b": "Setup media · south"}
        if heldout
        else {
            "installer-a": "Installer — primary",
            "installer-b": "Installer — archive",
        }
    )
    disks = (
        {"disk-a": "Volume Cedar 32 GB", "disk-b": "Volume Maple 64 GB"}
        if heldout
        else {"disk-a": "System disk 24 GB", "disk-b": "Data disk 48 GB"}
    )
    goals = {
        "persist-setting": (
            f"Set {setting} to {'enabled' if config.target_enabled else 'disabled'}, "
            "save the setting, and use the screen's reboot control to confirm "
            "that it remains saved after restart."
        ),
        "setup-wizard": (
            f"Complete setup using {profiles[config.target_profile]}. "
            "Review and accept the setup consent, then finish the wizard."
        ),
        "boot-entry": (
            f"Boot {installers[config.target_boot]} from the boot menu and "
            "reach its installer."
        ),
        "synthetic-install": (
            f"Install the synthetic system on {disks[config.target_disk]}, "
            "confirm the installation, and use the screen's reboot control "
            "to verify the installed system after restart."
        ),
    }
    return TaskManifest(
        task_id=f"simulator-{config.kind}",
        task_version="simulator-tasks-v2",
        goal=goals[config.kind],
        setup_ref=f"simulator-private:tasks-v2/{config.kind}/{config.variant}/setup",
        reset_ref=f"simulator-private:tasks-v2/{config.kind}/seeded-reset",
        success_oracle_ref=f"grader-private:tasks-v2/{config.kind}",
        allowed_actions=(
            "key_press",
            "pointer_move",
            "pointer_click",
            "scroll",
            "release_all",
        ),
        budgets=TaskBudgets(
            max_actions=80,
            max_duration_seconds=180.0,
            max_model_calls=60,
            max_model_tokens=12000,
            max_cost_usd=0.0,
        ),
        faults=FaultConfiguration(seed=config.seed),
    )


class TaskSpec(_TaskRecord):
    """Canonical catalog record. Its manifest alone is still evaluator-owned."""

    version: Literal[2] = 2
    kind: TaskKind
    seed: Seed
    variant: TaskVariant
    fixture: TaskFixtureConfig
    manifest: TaskManifest

    @model_validator(mode="after")
    def matches_catalog(self) -> Self:
        expected = _fixture_config(self.kind, self.seed, self.variant)
        if self.fixture != expected or self.manifest != _manifest(expected):
            raise ValueError("task specification must match its versioned catalog")
        return self


def task_spec(
    kind: TaskKind, *, seed: int = 0, variant: TaskVariant = "dev-classic"
) -> TaskSpec:
    """Resolve one reproducible evaluator-owned catalog entry."""
    config = _fixture_config(kind, seed, variant)
    return TaskSpec(
        kind=config.kind,
        seed=config.seed,
        variant=config.variant,
        fixture=config,
        manifest=_manifest(config),
    )


def _state_grade(spec: TaskSpec, state: TaskSnapshot) -> TaskGrade:
    """Read persisted target facts and required milestones, independently of HID."""
    if (state.kind, state.seed, state.variant) != (spec.kind, spec.seed, spec.variant):
        raise ValueError("task snapshot does not belong to this episode")
    expected = spec.fixture
    if spec.kind == "persist-setting":
        saved_boot = state.setting_saved_boot
        reloaded = saved_boot is not None and state.boots > saved_boot
        if reloaded and state.setting_saved:
            correct = (
                state.screen == "setting"
                and state.saved_enabled == expected.target_enabled
                and state.draft_enabled == expected.target_enabled
                and not state.reboot_requested
            )
            return TaskGrade(
                status="succeeded" if correct else "failed",
                reason=(
                    "requested saved setting independently verified after reboot"
                    if correct
                    else "reboot restored a different setting than requested"
                ),
            )
        if state.boots > 0 and not state.setting_saved:
            return TaskGrade(
                status="failed", reason="target rebooted before any setting was saved"
            )
    elif spec.kind == "setup-wizard":
        if state.wizard_finished:
            correct = (
                state.screen == "wizard-complete"
                and state.profile == expected.target_profile
                and state.consent
                and state.wizard_reviewed
            )
            return TaskGrade(
                status="succeeded" if correct else "failed",
                reason=(
                    "requested profile, validated consent, review, and finish verified"
                    if correct
                    else "wizard finished without the requested validated configuration"
                ),
            )
    elif spec.kind == "boot-entry":
        if state.boot_destination is not None:
            correct = (
                state.screen == "boot-installer"
                and state.boot_destination == "installer"
                and state.boot_choice == expected.target_boot
            )
            return TaskGrade(
                status="succeeded" if correct else "failed",
                reason=(
                    "selected boot entry reached its intended installer"
                    if correct
                    else "a different boot entry reached its destination"
                ),
            )
    elif spec.kind == "synthetic-install":
        if state.installation_written and state.disk_choice != expected.target_disk:
            return TaskGrade(
                status="failed", reason="synthetic installation wrote the wrong disk"
            )
        written_boot = state.installation_written_boot
        if state.installation_booted:
            correct = (
                state.screen == "install-booted"
                and state.disk_choice == expected.target_disk
                and state.installation_confirmed
                and state.installation_written
                and written_boot is not None
                and state.boots > written_boot
                and not state.reboot_requested
            )
            return TaskGrade(
                status="succeeded" if correct else "failed",
                reason=(
                    "confirmed installation and persisted post-reboot system verified"
                    if correct
                    else "post-reboot state lacks required installation milestones"
                ),
            )
    return TaskGrade(status="in_progress", reason="required task milestones incomplete")


class TaskEpisode:
    """Private evaluator lifecycle and grades around an unchanged public backend.

    ``service_lifecycle`` performs only a reboot explicitly requested through the
    target UI. It exposes no private power tool to a planner and consults no
    success criterion when deciding whether to service that request. The timeout
    is sampled by ``grade``; this is not a background runner or action accountant.
    """

    def __init__(
        self, session: BrowserSession, spec: TaskSpec, clock: Callable[[], float]
    ) -> None:
        from collider_kvm.backends.simulator import SimulatorBackend

        self._session = session
        self.spec = spec
        self.backend = SimulatorBackend(session)
        self._clock = clock
        self._last_clock: float | None = None
        self._terminal: TaskGrade | None = None
        self._deadline = self._now() + self.manifest.budgets.max_duration_seconds

    @property
    def manifest(self) -> TaskManifest:
        return self.spec.manifest

    def agent_task(self) -> AgentTask:
        return self.manifest.agent_task()

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("task clock must return a finite monotonic number")
        if not math.isfinite(value) or (
            self._last_clock is not None and value < self._last_clock
        ):
            raise ValueError("task clock must return a finite monotonic number")
        self._last_clock = float(value)
        return float(value)

    async def reset(self, spec: TaskSpec | None = None) -> None:
        """Reset a connected episode, discarding UI navigation/hover.

        A disconnected episode must be closed and replaced with ``open_task``;
        reset does not recover ownership of interrupted native work.
        """
        spec = TaskSpec.model_validate(spec or self.spec)
        async with self._session.lock:
            if not self._session.available():
                raise ConnectionError("task reset target is disconnected")
            self._session.observation = None
            self._session.generation += 1

            async def configure() -> None:
                # This complete lifecycle is already owned by lifecycle().
                await self._session._replace_fixture_page(seed=spec.seed)
                await self._session.page.evaluate(
                    "config => window.fixture.configure(config)",
                    spec.fixture.model_dump(),
                )
                self.spec = spec
                self._terminal = None
                self._deadline = (
                    self._now() + self.manifest.budgets.max_duration_seconds
                )

            try:
                await self._session.lifecycle(configure())
            except BaseException:
                # A partially configured page is not a usable task target.
                self._session.connected = False
                raise

    async def _snapshot(self) -> TaskSnapshot:
        return TaskSnapshot.model_validate(
            await self._session.page.evaluate("() => window.fixture.state()")
        )

    async def snapshot_state(self) -> TaskSnapshot:
        async with self._session.lock:
            return await self._session.lifecycle(self._snapshot())

    async def service_lifecycle(self) -> bool:
        """Service a UI reboot only when its target-side lifecycle is verified.

        Reload completion alone does not establish that persisted episode state
        survived. A failed or interrupted reload leaves the target unusable for
        further public input; this does not claim native work was rolled back.
        """
        async with self._session.lock:
            if not self._session.available():
                raise ConnectionError("task lifecycle target is disconnected")
            return await self._session.lifecycle(self._service_lifecycle())

    async def _service_lifecycle(self) -> bool:
        expected_identity = (self.spec.kind, self.spec.seed, self.spec.variant)
        try:
            state = await self._snapshot()
            if (state.kind, state.seed, state.variant) != expected_identity:
                raise RuntimeError(
                    "task lifecycle state has a different episode identity"
                )
            if not state.reboot_requested:
                return False
            self._session.observation = None
            self._session.generation += 1
            if state.boots == 2**53 - 1:
                raise ValueError("task reboot counter exhausted")
            await self._session.page.reload(wait_until="load")
            reloaded = await self._snapshot()
            if (
                reloaded.kind,
                reloaded.seed,
                reloaded.variant,
            ) != expected_identity:
                raise RuntimeError("task reboot did not preserve episode identity")
            if reloaded.boots != state.boots + 1:
                raise RuntimeError(
                    "task reboot did not advance the boot count exactly once"
                )
            if reloaded.reboot_requested:
                raise RuntimeError("task reboot did not consume the UI request")
            return True
        except BaseException:
            self._session.connected = False
            self._session.observation = None
            raise

    async def grade(self) -> TaskGrade:
        """Grade a connected episode, preserving its terminal verdict while usable.

        Disconnection raises an infrastructure error even after a terminal grade
        was latched. No model statement is an input, and no native rollback is
        implied by refusing to grade an interrupted episode.
        """
        async with self._session.lock:
            if not self._session.available():
                raise ConnectionError("task grading target is disconnected")
            if self._terminal is not None:
                return self._terminal
            if self._now() >= self._deadline:
                verdict = TaskGrade(
                    status="timed_out", reason="episode deadline reached"
                )
            else:
                verdict = _state_grade(
                    self.spec, await self._session.lifecycle(self._snapshot())
                )
            if verdict.status != "in_progress":
                self._terminal = verdict
            return verdict


@asynccontextmanager
async def open_task(
    spec: TaskSpec,
    *,
    geometry: CoordinateTransform | None = None,
    clock: Callable[[], float] = monotonic,
) -> AsyncIterator[TaskEpisode]:
    """Open one actual offline Chromium target with private evaluator controls."""
    spec = TaskSpec.model_validate(spec)
    geometry = _validate_geometry(geometry or default_geometry())
    session = BrowserSession(geometry, fixture_asset="tasks.html")
    await session.start(seed=spec.seed, saved_state=None)
    try:
        async with session.lock:

            async def configure() -> None:
                await session.page.evaluate(
                    "config => window.fixture.configure(config)",
                    spec.fixture.model_dump(),
                )

            await session.lifecycle(configure())
        yield TaskEpisode(session, spec, clock)
    except BaseException as error:
        try:
            await session.close()
        except Exception as cleanup_error:
            error.add_note(f"task cleanup also failed: {type(cleanup_error).__name__}")
        raise
    else:
        await session.close()
