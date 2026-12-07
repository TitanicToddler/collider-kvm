"""Real screenshot/HID fault evidence; all private inspection is evaluator-only."""

import asyncio
import json
from typing import Any

import pytest
from pydantic import ValidationError

from collider_kvm.contracts import (
    Action,
    ActionProposal,
    AgentTask,
    CoordinateTransform,
    Dimensions,
    KeyPress,
    Observation,
    Point,
    PointerClick,
    ReleaseAll,
)
from collider_kvm.simulator import session as session_module
from collider_kvm.simulator.controller import (
    ControllerProtocolError,
    Envelope,
    _decode,
    run_controller,
)
from collider_kvm.simulator.faults import (
    FaultEvent,
    FaultHarness,
    FaultPhase,
    FaultSchedule,
    fault_manifest,
    open_fault_simulator,
    seeded_schedule,
)
from collider_kvm.simulator.session import (
    SimulatorInfrastructureError,
    default_geometry,
)
from collider_kvm.simulator.tasks import open_task, task_spec
from tests.backend_harness import assert_preview_image
from tests.runtime_helpers import fixture_operator


def schedule(
    event_kind: str, phase: FaultPhase = "before_apply", **fields: Any
) -> FaultSchedule:
    return FaultSchedule.model_validate(
        {
            "seed": 0,
            "events": (
                {
                    "event_id": "private-injection",
                    "kind": event_kind,
                    "phase": phase,
                    "occurrence": 1,
                    **fields,
                },
            ),
        }
    )


def action(frame: Observation, operation: Any = None) -> Action:
    return Action(
        run_id="fault-regression",
        action_id="input",
        target_id=frame.target_id,
        observation_id=frame.observation_id,
        connection_generation=frame.connection_generation,
        operation=operation or KeyPress(key="ENTER"),
        risk="low",
    )


async def click(run: FaultHarness, selector: str) -> Any:
    frame = await run.backend.observe()
    assert_preview_image(frame)
    box = await run._session.page.locator(selector).bounding_box()
    assert box is not None
    point = Point(
        space="preview",
        x=int(
            (box["x"] + box["width"] / 2)
            * frame.geometry.preview.width
            / frame.geometry.native.width
        ),
        y=int(
            (box["y"] + box["height"] / 2)
            * frame.geometry.preview.height
            / frame.geometry.native.height
        ),
    )
    return await run.backend.send(action(frame, PointerClick(point=point)))


def test_before_and_after_effect_have_identical_public_uncertainty() -> None:
    async def scenario() -> None:
        replies = []
        for phase in ("before_apply", "after_apply"):
            plan = schedule("transport_failure", phase)
            async with open_fault_simulator(plan) as run:
                frame = await run.backend.observe()
                assert_preview_image(frame)
                sent = action(frame)
                reply = await run.backend.send(sent)
                assert reply.status == "uncertain" and reply.application == "unknown"
                replies.append(reply.model_dump(exclude={"acknowledged_at"}))
                state = json.loads(await run.snapshot_json())
                assert state["counter"] == (phase == "after_apply")
                assert (await run.backend.status()).connected
                assert run._session.observation is None
                replay = await run.backend.send(sent)
                assert replay.status == "rejected"
                assert json.loads(await run.snapshot_json()) == state
                (trace,) = run.engine.traces
                assert trace.phase == phase and trace.outcome == "completed"
                assert json.loads(trace.target_state_json or "null") == state
                assert run.engine.pending == ()
                public = json.dumps(replies[-1])
                for private in (
                    "private-injection",
                    "before_apply",
                    "after_apply",
                    "dispatch_completed",
                    "seed",
                ):
                    assert private not in public
                assert {
                    name for name in dir(run.backend) if not name.startswith("_")
                } == {"status", "observe", "send"}
        assert {k: v for k, v in replies[0].items() if k != "target_id"} == {
            k: v for k, v in replies[1].items() if k != "target_id"
        }

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before_apply", "after_apply"])
@pytest.mark.parametrize("kind", ["disconnect", "auth_expiry"])
def test_outage_preserves_target_and_requires_explicit_reconnect(
    kind: str, phase: FaultPhase
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(schedule(kind, phase)) as run:
            frame = await run.backend.observe()
            reply = await run.backend.send(action(frame))
            assert reply.status == "uncertain" and reply.application == "unknown"
            state = json.loads(await run.snapshot_json())
            assert state["counter"] == (phase == "after_apply")
            assert not (await run.backend.status()).connected
            with pytest.raises(ConnectionError):
                await run.backend.observe()
            if kind == "auth_expiry":
                with pytest.raises(ConnectionError):
                    await run.reconnect()
            await run.reconnect(refresh_auth=kind == "auth_expiry")
            assert (
                await run.backend.status()
            ).connection_generation == frame.connection_generation + 1
            stale = await run.backend.send(action(frame))
            assert stale.error is not None and stale.error.code == "stale_connection"
            fresh = await run.backend.observe()
            assert_preview_image(fresh)
            assert (await run.backend.send(action(fresh))).status == "accepted"
            assert (
                json.loads(await run.snapshot_json())["counter"] == state["counter"] + 1
            )
            assert len(run.engine.traces) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before_apply", "after_apply"])
def test_latency_cancellation_at_logical_boundary_preserves_private_effect(
    phase: FaultPhase,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(
            schedule("latency", phase, delay_seconds=2.0)
        ) as run:
            frame = await run.backend.observe()
            pending = asyncio.create_task(run.backend.send(action(frame)))
            await asyncio.wait_for(
                run.engine.entered["private-injection"].wait(), timeout=1.0
            )
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert json.loads(await run.snapshot_json())["counter"] == (
                phase == "after_apply"
            )
            (trace,) = run.engine.traces
            assert trace.outcome == "cancelled" and trace.phase == phase
            assert run._session.observation is None

    asyncio.run(scenario())


def test_seeded_logical_trigger_ignores_wall_clock_and_status_queries() -> None:
    async def scenario() -> None:
        histories = []
        for noise in (0.0, 0.02):
            async with open_fault_simulator(seeded_schedule(2)) as run:
                for _ in range(3):
                    for _ in range(3 if noise else 1):
                        await run.backend.status()
                    await asyncio.sleep(noise)
                    frame = await run.backend.observe()
                    await run.backend.send(action(frame))
                histories.append([trace.model_dump() for trace in run.engine.traces])
                assert (
                    json.loads(await run.snapshot_json())["counter"] == 4
                )  # seed2 baseline2 + two effects
        assert histories[0] == histories[1]

    asyncio.run(scenario())


def test_cached_native_video_cannot_pass_new_render_challenge() -> None:
    async def scenario() -> None:
        async with open_fault_simulator(
            schedule("stale_frame", "before_observe", occurrence=2)
        ) as run:
            first = await run.backend.observe()
            assert_preview_image(first)
            with pytest.raises(
                SimulatorInfrastructureError, match="capture unavailable"
            ) as error:
                await run.backend.observe()
            assert error.value.stage == "capture"
            assert "render challenge" in str(error.value.__cause__)
            assert run._session.observation is None
            assert (await run.backend.status()).connected
            (trace,) = run.engine.traces
            assert trace.kind == "stale_frame" and trace.outcome == "completed"
            fresh = (
                await run.backend.observe()
            )  # explicit next observation, no hidden retry
            assert_preview_image(fresh)
            assert fresh.capture.liveness == "verified"
            assert fresh.observation_id != first.observation_id

    asyncio.run(scenario())


def test_resolution_changes_and_return_invalidate_coordinates_and_decode_pixels() -> (
    None
):
    async def scenario() -> None:
        alternate = CoordinateTransform(
            native=Dimensions(width=800, height=600),
            preview=Dimensions(width=320, height=240),
        )
        plan = FaultSchedule(
            seed=0,
            events=(
                FaultEvent(
                    event_id="resize",
                    kind="resolution",
                    phase="before_observe",
                    occurrence=2,
                    geometry=alternate,
                ),
                FaultEvent(
                    event_id="restore",
                    kind="resolution",
                    phase="before_observe",
                    occurrence=4,
                    geometry=default_geometry(),
                ),
            ),
        )
        async with open_fault_simulator(plan) as run:
            old = await run.backend.observe()
            changed = await run.backend.observe()
            assert changed.geometry == alternate
            assert_preview_image(changed)
            assert (await run.backend.send(action(old))).status == "rejected"
            assert (await click(run, "#increment")).status == "accepted"
            assert json.loads(await run.snapshot_json())["counter"] == 1
            restored = await run.backend.observe()
            assert restored.geometry == old.geometry
            assert_preview_image(restored)
            assert (await run.backend.send(action(old))).status == "rejected"
            assert len(run.engine.traces) == 2

    asyncio.run(scenario())


def test_dropped_primary_key_release_is_compensated_in_finally() -> None:
    async def scenario() -> None:
        async with open_fault_simulator(
            schedule("drop_key_release", operation="key_press")
        ) as run:
            await run._session.page.evaluate("""() => {
                window.held = {};
                document.addEventListener('keydown', e => {window.held[e.code] = true});
                document.addEventListener('keyup', e => {delete window.held[e.code]});
            }""")
            frame = await run.backend.observe()
            assert (await run.backend.send(action(frame))).status == "accepted"
            assert (
                await run._session.page.evaluate("() => Object.keys(window.held)") == []
            )
            assert json.loads(await run.snapshot_json())["counter"] == 1
            (trace,) = run.engine.traces
            assert trace.outcome == "completed"
            assert trace.dispatch_evidence == "dispatch_completed"
            assert run.engine.report().completed == 1
            frame = await run.backend.observe()
            assert (
                await run.backend.send(action(frame, ReleaseAll()))
            ).status == "accepted"
            assert (
                await run._session.page.evaluate("() => Object.keys(window.held)") == []
            )
            assert json.loads(await run.snapshot_json())["counter"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before_apply", "after_apply"])
def test_controller_process_kill_restart_preserves_live_target(
    phase: FaultPhase,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(schedule("controller_crash", phase)) as run:
            browser, page, context = (
                run._session.browser,
                run._session.page,
                run._session.context,
            )
            old = await run.backend.observe()
            task = AgentTask(
                task_id="counter",
                goal="Increment the counter",
                allowed_actions=("key_press",),
                budgets=task_spec("boot-entry").manifest.budgets,
            )
            result = await run_controller(
                run,
                task,
                (ActionProposal(operation=KeyPress(key="ENTER"), risk="low"),),
            )
            assert result.returncode == -9 and not result.completed
            assert result.socket_guard_verified and result.acknowledgements == ()
            state = json.loads(await run.snapshot_json())
            assert state["counter"] == (phase == "after_apply") and state["boots"] == 0
            (trace,) = run.engine.traces
            assert (
                trace.controller_pid == result.pid and trace.controller_returncode == -9
            )
            await run.reconnect()
            operator = fixture_operator((await run.backend.status()).target_id)
            token = operator.ledger.state()[2]
            assert token is not None
            operator.pause()
            await operator.resolve(
                run.backend,
                expected_token=token,
                reason="independent target counter inspected; abandon dead controller action",
            )
            operator.resume()
            replacement = await run_controller(
                run, task, (ActionProposal(operation=KeyPress(key="ESC"), risk="low"),)
            )
            assert replacement.completed and replacement.returncode == 0
            assert replacement.socket_guard_verified
            assert replacement.pid != result.pid and replacement.epoch != result.epoch
            assert len(replacement.acknowledgements) == 1
            assert (
                run._session.browser is browser
                and run._session.page is page
                and run._session.context is context
            )
            assert json.loads(await run.snapshot_json())["counter"] == state["counter"]
            stale = await run.backend.send(action(old))
            assert stale.error is not None and stale.error.code == "stale_connection"

    asyncio.run(scenario())


def test_task_fault_trace_and_manifest_never_enter_agent_projection() -> None:
    async def scenario() -> None:
        plan = schedule("transport_failure", "after_apply")
        spec = task_spec("boot-entry", seed=0)
        async with open_fault_simulator(plan, spec=spec) as run:
            assert run.episode is not None
            manifest = json.loads(fault_manifest(run.episode, plan))
            assert manifest["faults"]["mode"] == "profile"
            public = run.episode.agent_task().model_dump_json()
            for hidden in (
                "fault",
                "profile_ref",
                "seed",
                "target_boot",
                "private-injection",
                "oracle",
            ):
                assert hidden not in public
            reply = await click(run, f"#boot-{spec.fixture.target_boot}")
            assert reply.status == "uncertain"
            assert (await run.episode.grade()).status == "in_progress"
            assert (await click(run, "#boot-launch")).status == "accepted"
            assert (await run.episode.grade()).status == "succeeded"
            assert run.engine.pending == ()

    asyncio.run(scenario())


def test_private_task_grader_distinguishes_identical_ambiguous_final_actions() -> None:
    async def scenario() -> None:
        replies, grades = [], []
        for phase in ("before_apply", "after_apply"):
            plan = schedule("transport_failure", phase, occurrence=2)
            spec = task_spec("boot-entry")
            async with open_fault_simulator(plan, spec=spec) as run:
                assert run.episode is not None
                assert (
                    await click(run, f"#boot-{spec.fixture.target_boot}")
                ).status == "accepted"
                reply = await click(run, "#boot-launch")
                assert reply.status == "uncertain" and reply.application == "unknown"
                replies.append(reply.model_dump(exclude={"acknowledged_at"}))
                grades.append((await run.episode.grade()).status)
                state = await run.episode.snapshot_state()
                assert state.boot_choice == spec.fixture.target_boot
                assert state.boot_destination == (
                    "installer" if phase == "after_apply" else None
                )
                assert state.screen == (
                    "boot-installer" if phase == "after_apply" else "boot-menu"
                )
                assert run.engine.report().completed == 1
        assert {k: v for k, v in replies[0].items() if k != "target_id"} == {
            k: v for k, v in replies[1].items() if k != "target_id"
        }
        assert grades == ["in_progress", "succeeded"]

    asyncio.run(scenario())


@pytest.mark.parametrize("death", ["page", "browser"])
@pytest.mark.parametrize("latched", [False, True])
def test_physical_death_blocks_grading_cache_reset_and_observation(
    death: str, latched: bool
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(
            FaultSchedule(seed=0, events=()), spec=task_spec("boot-entry")
        ) as run:
            assert run.episode is not None
            episode = run.episode
            if latched:
                await click(run, f"#boot-{episode.spec.fixture.target_boot}")
                await click(run, "#boot-launch")
                assert (await episode.grade()).status == "succeeded"
            prior = episode._terminal
            generation = run._session.generation
            if death == "page":
                await run._session.page.close()
            else:
                assert run._session.browser is not None
                await run._session.browser.close()
            # grade must probe availability itself before returning an old cache.
            with pytest.raises(ConnectionError, match="disconnected"):
                await episode.grade()
            assert (
                episode._terminal == prior
            )  # historical evidence is retained, not fresh grade
            with pytest.raises(ConnectionError, match="disconnected"):
                await episode.reset()
            assert run._session.generation == generation
            assert (
                not run._session.connected
                and not (await run.backend.status()).connected
            )
            with pytest.raises(ConnectionError):
                await run.backend.observe()
            with pytest.raises(ConnectionError):
                await episode.service_lifecycle()

    asyncio.run(scenario())


def test_never_resolving_repaint_has_bounded_infrastructure_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_task(task_spec("persist-setting")) as episode:
            await episode.backend.observe()
            await episode._session.page.evaluate("""() => {
                window.fixture = Object.freeze({...window.fixture, repaint: () => new Promise(() => {})});
            }""")
            monkeypatch.setattr(session_module, "CAPTURE_TIMEOUT_SECONDS", 0.03)
            with pytest.raises(SimulatorInfrastructureError) as error:
                await asyncio.wait_for(episode.backend.observe(), timeout=1.0)
            assert error.value.stage == "capture" and isinstance(
                error.value.__cause__, TimeoutError
            )
            assert episode._session.observation is None
            assert not (await episode.backend.status()).connected
            with pytest.raises(ConnectionError):
                await episode.grade()
            with pytest.raises(ConnectionError):
                await episode.reset()

    asyncio.run(scenario())


@pytest.mark.parametrize("data", [b"", b"{}", b"x\n", b"a" * (4 * 1024 * 1024 + 1)])
def test_controller_rejects_malformed_or_oversized_frames(data: bytes) -> None:
    with pytest.raises((ControllerProtocolError, ValidationError)):
        _decode(data, epoch="current")


def test_controller_rejects_old_epoch() -> None:
    frame = (
        Envelope(epoch="old", request_id=1, method="observe").model_dump_json() + "\n"
    ).encode()
    with pytest.raises(ControllerProtocolError, match="epoch"):
        _decode(frame, epoch="current")


@pytest.mark.parametrize("seed", [True, -1, 2**32, "0", 0.5])
def test_seeded_schedule_rejects_invalid_uint32(seed: Any) -> None:
    with pytest.raises(ValueError):
        seeded_schedule(seed)


@pytest.mark.parametrize(
    "patch",
    [
        {"kind": "stale_frame", "phase": "before_apply"},
        {"kind": "resolution"},
        {"kind": "latency", "delay_seconds": 0.0},
        {"kind": "transport_failure", "delay_seconds": 0.1},
        {"occurrence": 0},
        {"occurrence": True},
        {"extra": "hidden"},
        {"kind": "drop_key_release", "operation": "pointer_click"},
    ],
)
def test_fault_configuration_is_strict_and_coherent(patch: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        schedule("transport_failure", **patch)


def test_schedule_rejects_duplicate_triggers_and_accounts_for_unfired_events() -> None:
    event = FaultEvent(
        event_id="one", kind="transport_failure", phase="before_apply", occurrence=2
    )
    with pytest.raises(ValidationError):
        FaultSchedule(
            seed=0, events=(event, event.model_copy(update={"event_id": "two"}))
        )

    async def scenario() -> None:
        async with open_fault_simulator(FaultSchedule(seed=0, events=(event,))) as run:
            frame = await run.backend.observe()
            await run.backend.send(action(frame))
            assert run.engine.pending == ("one",) and run.engine.traces == []
            report = run.engine.report()
            assert (report.planned, report.attempted, report.completed) == (1, 0, 0)

    asyncio.run(scenario())


def test_dropped_release_transport_error_is_accounted_and_does_not_arm_next_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(
            schedule("drop_key_release", operation="key_press")
        ) as run:
            down = run._session.page.keyboard.down

            async def down_then_fail(key: str) -> None:
                await down(key)
                raise OSError("injected native acknowledgement loss")

            with monkeypatch.context() as patch:
                patch.setattr(run._session.page.keyboard, "down", down_then_fail)
                reply = await run.backend.send(action(await run.backend.observe()))
            assert reply.status == "uncertain"
            assert json.loads(await run.snapshot_json())["counter"] == 1
            (trace,) = run.engine.traces
            assert trace.outcome == "failed" and trace.dispatch_evidence == "unknown"
            assert not run.engine.drop_release
            assert (
                run.engine.report().attempted == 1
                and run.engine.report().completed == 0
            )
            frame = await run.backend.observe()
            await run.backend.send(action(frame, ReleaseAll()))
            frame = await run.backend.observe()
            assert (await run.backend.send(action(frame))).status == "accepted"
            assert json.loads(await run.snapshot_json())["counter"] == 2

    asyncio.run(scenario())


def test_controller_canceled_rpc_drains_before_next_step() -> None:
    async def scenario() -> None:
        async with open_fault_simulator(schedule("latency", delay_seconds=0.1)) as run:
            task = AgentTask(
                task_id="counter",
                goal="Increment counter",
                allowed_actions=("key_press",),
                budgets=task_spec("boot-entry").manifest.budgets,
            )
            result = await run_controller(
                run,
                task,
                (
                    ActionProposal(
                        operation=KeyPress(key="ENTER"),
                        risk="low",
                        timeout_seconds=0.01,
                    ),
                    ActionProposal(operation=KeyPress(key="ENTER"), risk="low"),
                ),
            )
            assert (
                not result.completed and "TargetQuarantinedError" in result.diagnostics
            )
            assert [ack.status for ack in result.acknowledgements] == ["uncertain"]
            assert json.loads(await run.snapshot_json())["counter"] == 0
            assert run.engine.report().completed == 0
            assert run.engine.traces[0].outcome == "cancelled"

    asyncio.run(scenario())


def test_concurrent_controller_is_rejected_before_it_can_replace_crash_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(FaultSchedule(seed=0, events=())) as run:
            task = AgentTask(
                task_id="counter",
                goal="Increment counter",
                allowed_actions=("key_press",),
                budgets=task_spec("boot-entry").manifest.budgets,
            )
            entered, release = asyncio.Event(), asyncio.Event()
            original = run.backend.send

            async def blocked(sent: Action) -> Any:
                entered.set()
                await release.wait()
                return await original(sent)

            monkeypatch.setattr(run.backend, "send", blocked)
            proposal = (ActionProposal(operation=KeyPress(key="ENTER"), risk="low"),)
            first = asyncio.create_task(run_controller(run, task, proposal))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                controller = run.engine.controller
                with pytest.raises(ControllerProtocolError, match="already active"):
                    await run_controller(run, task, proposal)
                assert run.engine.controller is controller
            finally:
                release.set()
            assert (await first).completed

    asyncio.run(scenario())


def test_observation_queue_wait_is_bounded_without_mutating_other_lock_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(FaultSchedule(seed=0, events=())) as run:
            frame = await run.backend.observe()
            entered = asyncio.Event()
            capture = run._session.capture

            async def record_capture() -> Observation:
                entered.set()
                return await capture()

            monkeypatch.setattr(run._session, "capture", record_capture)
            monkeypatch.setattr(session_module, "CAPTURE_TIMEOUT_SECONDS", 0.03)
            async with run._session.lock:
                with pytest.raises(SimulatorInfrastructureError) as error:
                    await asyncio.wait_for(run.backend.observe(), timeout=1)
                assert isinstance(error.value.__cause__, TimeoutError)
                assert run._session.observation == frame
                assert run._session.lock.locked() and not entered.is_set()
                assert not run._session.page.is_closed()
            assert (await run.backend.status()).connected
            assert (await run.backend.send(action(frame))).status == "accepted"

    asyncio.run(scenario())


def test_observation_after_queue_wait_receives_its_full_capture_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(FaultSchedule(seed=0, events=())) as run:
            frame = await run.backend.observe()
            capture = run._session._capture_frame
            entered = asyncio.Event()

            async def delayed_capture() -> Observation:
                entered.set()
                await asyncio.sleep(0.5)
                return await capture()

            monkeypatch.setattr(session_module, "CAPTURE_TIMEOUT_SECONDS", 1.0)
            monkeypatch.setattr(run._session, "_capture_frame", delayed_capture)
            async with run._session.lock:
                pending = asyncio.create_task(run.backend.observe())
                await asyncio.sleep(0.7)
                assert not entered.is_set()
                assert run._session.observation == frame
            observed = await asyncio.wait_for(pending, timeout=3)
            assert_preview_image(observed)
            assert entered.is_set() and observed.observation_id != frame.observation_id
            assert not run._session.page.is_closed()
            assert (await run.backend.status()).connected
            assert (await run.backend.send(action(frame))).status == "rejected"
            assert (await run.backend.send(action(observed))).status == "accepted"
            assert json.loads(await run.snapshot_json())["counter"] == 1

    asyncio.run(scenario())


def test_cancelled_private_metadata_does_not_erase_delivered_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(schedule("disconnect")) as run:
            frame = await run.backend.observe()
            entered, never = asyncio.Event(), asyncio.Event()

            async def blocked_truth() -> str | None:
                entered.set()
                await never.wait()
                return None

            with monkeypatch.context() as patch:
                patch.setattr(run.engine, "_truth", blocked_truth)
                pending = asyncio.create_task(run.backend.send(action(frame)))
                await asyncio.wait_for(entered.wait(), timeout=1)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            (trace,) = run.engine.traces
            assert trace.kind == "disconnect" and trace.outcome == "completed"
            assert (
                trace.metadata_status == "cancelled" and trace.target_state_json is None
            )
            assert not (await run.backend.status()).connected
            assert run.engine.pending == () and run.engine.report().completed == 1

    asyncio.run(scenario())


def test_cancelled_dropped_release_metadata_cannot_retain_pre_dispatch_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_fault_simulator(
            schedule("drop_key_release", operation="key_press")
        ) as run:
            frame = await run.backend.observe()
            original = run.engine._truth
            entered, never = asyncio.Event(), asyncio.Event()
            calls = 0

            async def second_snapshot_blocks() -> str | None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    return await original()
                entered.set()
                await never.wait()
                return None

            with monkeypatch.context() as patch:
                patch.setattr(run.engine, "_truth", second_snapshot_blocks)
                pending = asyncio.create_task(run.backend.send(action(frame)))
                await asyncio.wait_for(entered.wait(), timeout=1)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            (trace,) = run.engine.traces
            assert trace.outcome == "completed"
            assert trace.dispatch_evidence == "dispatch_completed"
            assert trace.metadata_status == "cancelled"
            assert trace.target_state_json is None
            assert not run.engine.drop_release
            assert json.loads(await run.snapshot_json())["counter"] == 1
            assert run.engine.report().completed == 1
            await run._session.reconnect_inputs()
            run._session.connected = True
            await run.backend.send(action(await run.backend.observe(), ReleaseAll()))

    asyncio.run(scenario())


def test_startup_failure_is_classified_and_retains_original_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        class BrokenDriver:
            async def start(self) -> None:
                raise OSError("original native startup evidence")

        monkeypatch.setattr(session_module, "async_playwright", BrokenDriver)
        session = session_module.BrowserSession(default_geometry())
        with pytest.raises(SimulatorInfrastructureError) as error:
            await session.start(seed=0, saved_state=None)
        assert error.value.stage == "startup"
        assert isinstance(error.value.__cause__, OSError)
        assert "original native startup evidence" in str(error.value.__cause__)
        assert session.closed and not session.connected

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_fault_and_controller_versions_are_strict(version: Any) -> None:
    with pytest.raises(ValidationError):
        FaultSchedule.model_validate({"version": version, "seed": 0, "events": ()})
    with pytest.raises(ValidationError):
        Envelope.model_validate(
            {"version": version, "epoch": "one", "request_id": 0, "method": "start"}
        )


def test_wildcard_and_filtered_counters_cannot_overlap_at_different_ordinals() -> None:
    with pytest.raises(ValidationError, match="overlapping"):
        FaultSchedule(
            seed=0,
            events=(
                FaultEvent(
                    event_id="all-second",
                    kind="transport_failure",
                    phase="before_apply",
                    occurrence=2,
                ),
                FaultEvent(
                    event_id="first-key",
                    kind="drop_key_release",
                    phase="before_apply",
                    occurrence=1,
                    operation="key_press",
                ),
            ),
        )


def test_failed_controller_injection_is_private_and_not_counted_as_delivery() -> None:
    async def scenario() -> None:
        async with open_fault_simulator(schedule("controller_crash")) as run:
            reply = await run.backend.send(action(await run.backend.observe()))
            assert reply.status == "uncertain" and reply.application == "unknown"
            assert reply.error is not None
            assert (
                "controller" not in reply.error.message
                and "before" not in reply.error.message
            )
            (trace,) = run.engine.traces
            assert trace.outcome == "failed" and trace.error_kind == "RuntimeError"
            assert run.engine.report().completed == 0
            assert json.loads(await run.snapshot_json())["counter"] == 0

    asyncio.run(scenario())


def test_task_outage_reconnect_does_not_reset_deadline_or_revive_failed_lifecycle() -> (
    None
):
    async def scenario() -> None:
        async with open_fault_simulator(
            schedule("disconnect"), spec=task_spec("boot-entry")
        ) as run:
            assert run.episode is not None
            episode = run.episode
            deadline = episode._deadline
            reply = await click(run, f"#boot-{episode.spec.fixture.target_boot}")
            assert reply.status == "uncertain"
            with pytest.raises(ConnectionError):
                await episode.grade()
            with pytest.raises(ConnectionError):
                await episode.reset()
            await run.reconnect()
            assert (
                episode._deadline == deadline
                and (await episode.grade()).status == "in_progress"
            )
            await run._session.page.evaluate("""() => {
                const old=window.fixture;
                window.fixture=Object.freeze({...old,state:()=>({...old.state(),kind:'setup-wizard'})});
            }""")
            with pytest.raises(RuntimeError, match="identity"):
                await episode.service_lifecycle()
            with pytest.raises(ConnectionError, match="no recoverable"):
                await run.reconnect()
            assert not (await run.backend.status()).connected

    asyncio.run(scenario())
