"""Loop, manual input and controls share existing durable authority and limits."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.agent.fake import ScriptedProvider
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.control import ControlError
from collider_kvm.journal.models import BudgetExceeded, ResumeError
from collider_kvm.runtime.job import Command, JobService
from tests.agent_helpers import WaitingProvider, decision, invoke, job, settled
from tests.runtime_helpers import fixture_operator


def test_loop_completion_is_unverified_and_durable(tmp_path: Path) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        async with job(tmp_path / "run", backend=backend) as service:
            await invoke(service, "run", "start")
            await settled(service)
            assert service.status()["phase"] == "model_complete"
            assert service.status()["completion_verified"] is False
            assert service.status()["steps"] == 2
            assert backend._target.confirmed and len(service.journal.actions()) == 1
            assert service.journal.reservations()[0].actual is not None
        async with job(tmp_path / "run", backend=backend) as reopened:
            assert reopened.status()["phase"] == "model_complete"
            assert (await invoke(reopened, "run", "another"))[
                "code"
            ] == "request_denied"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "limit",
    ["max_steps", "max_actions", "max_model_calls", "max_model_tokens", "max_cost_usd"],
)
def test_every_limit_precedes_input_or_provider_call(
    tmp_path: Path, limit: str
) -> None:
    async def scenario() -> None:
        provider = WaitingProvider(charged=True)
        provider.release.set()
        options: dict[str, Any] = {
            limit: 1
            if limit in {"max_steps", "max_actions"}
            else 0.0
            if limit == "max_cost_usd"
            else 0
        }
        async with job(tmp_path / "run", provider=provider, **options) as service:
            await invoke(service, "run", "start")
            await settled(service)
            assert service.status()["phase"] == "exhausted"
            assert len(service.journal.actions()) <= (
                1 if limit in {"max_steps", "max_actions"} else 0
            )
            assert provider.calls <= (1 if limit in {"max_steps", "max_actions"} else 0)

    asyncio.run(scenario())


def test_pause_during_request_late_result_cannot_dispatch_and_keeps_charge(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = WaitingProvider(charged=True)
        async with job(tmp_path / "run", provider=provider) as service:
            await invoke(service, "run", "start")
            await provider.entered.wait()
            usage = service.journal.state().usage
            assert (usage.model_calls, usage.model_tokens, usage.cost_microusd) == (
                1,
                10,
                5,
            )
            await invoke(service, "pause", "stop")
            await asyncio.gather(service._task, return_exceptions=True)  # type: ignore[arg-type]
            assert (await invoke(service, "resume", "too-soon"))[
                "code"
            ] == "request_denied"
            provider.release.set()
            while service.provider_pending:
                await asyncio.sleep(0)
            assert service.status()["phase"] == "paused"
            assert not service.journal.actions()
            assert service.journal.state().usage.model_tokens == 10
            await invoke(service, "resume", "resume")
            # This provider never declares completion; the persistent cap stops it.
            await settled(service)
            assert service.status()["phase"] == "exhausted"

    asyncio.run(scenario())


def test_provider_timeout_never_turns_a_late_reply_into_input(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = WaitingProvider(charged=True, timeout=0.01)
        async with job(tmp_path / "run", provider=provider) as service:
            await invoke(service, "run", "start")
            await settled(service)
            assert (
                service.status()["provider_pending"] is True
                and service.status()["phase"] == "error"
            )
            assert service.journal.reservations()[0].actual is None
            provider.release.set()
            while service.provider_pending:
                await asyncio.sleep(0)
            assert not service.journal.actions()
            assert service.journal.state().usage.model_tokens == 10
            assert (await invoke(service, "resume", "resume"))[
                "code"
            ] == "request_denied"

    asyncio.run(scenario())


def test_manual_and_loop_share_lifetime_step_cap(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = WaitingProvider()
        async with job(tmp_path / "run", max_steps=1, provider=provider) as service:
            view = await invoke(service, "observe", "view")
            await invoke(
                service,
                "action",
                "input",
                proposal=decision().proposal,
                observation_id=view["observation_id"],
            )
            await invoke(service, "run", "run")
            await settled(service)
            assert service.status()["phase"] == "exhausted"
            assert service.status()["steps"] == 1 and provider.calls == 0
            assert len(service.journal.actions()) == 1

    asyncio.run(scenario())


def test_elapsed_budget_blocks_calls_and_still_allows_cancel(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = WaitingProvider(charged=True)
        async with job(tmp_path / "run", provider=provider) as service:
            now = service.journal.state().last_wall
            service.journal._clock = lambda: now + 1000.0
            await invoke(service, "run", "run")
            await settled(service)
            assert service.status()["phase"] == "exhausted" and provider.calls == 0
            assert (await invoke(service, "cancel", "cancel"))["phase"] == "cancelled"

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["pause", "cancel", "takeover", "phase", "resume"])
def test_generic_resume_never_clears_other_host_control(
    tmp_path: Path, change: str
) -> None:
    async def scenario() -> None:
        async with job(tmp_path / "run") as service:
            await invoke(service, "pause", "pause")
            if change == "phase":
                service.operator.set_phase(phase="different", resource="another disk")
            else:
                getattr(service.operator, change)()
            assert (await invoke(service, "resume", "resume"))[
                "code"
            ] == "request_denied"
            assert not service.journal.actions()

    asyncio.run(scenario())


def test_pause_resume_across_service_restart_preserves_budget(tmp_path: Path) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        async with job(tmp_path / "run", backend=backend) as service:
            await invoke(service, "pause", "pause")
            assert service.status()["phase"] == "paused"
        async with job(tmp_path / "run", backend=backend) as reopened:
            await invoke(reopened, "resume", "resume")
            await settled(reopened)
            assert reopened.status()["phase"] == "model_complete"
            assert reopened.status()["steps"] == 2

    asyncio.run(scenario())


def test_manual_action_view_single_use_and_duplicate_request_id(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with job(tmp_path / "run") as service:
            frame = await invoke(service, "observe", "view")
            command = Command(
                method="action",
                request_id="input",
                proposal=decision().proposal,
                observation_id=str(frame["observation_id"]),
            )
            first = await service.command(command)
            assert first == await service.command(command)
            assert len(service.journal.actions()) == 1
            assert (
                await invoke(
                    service,
                    "action",
                    "input2",
                    proposal=decision().proposal,
                    observation_id=frame["observation_id"],
                )
            )["code"] == "request_denied"
            assert service.status()["phase"] == "ready"
            assert (await invoke(service, "observe", "view"))[
                "code"
            ] == "observation_consumed"
            with pytest.raises(ResumeError):
                await invoke(service, "pause", "input")
            assert service.status()["steps"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("invalidate", ["supersede", "epoch", "reopen"])
def test_historical_or_superseded_manual_view_is_never_a_grant(
    tmp_path: Path, invalidate: str
) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        async with job(tmp_path / "run", backend=backend) as service:
            frame = await invoke(service, "observe", "view")
            if invalidate == "supersede":
                await invoke(service, "observe", "new-view")
            elif invalidate == "epoch":
                service.operator.pause()
                service.operator.resume()
            else:
                service.journal._live_observation = None
            result = await invoke(
                service,
                "action",
                "input",
                proposal=decision().proposal,
                observation_id=frame["observation_id"],
            )
            assert result["code"] == "request_denied" and not service.journal.actions()

    asyncio.run(scenario())


def test_exact_prepared_approval_reuses_model_and_cannot_be_cleared_by_tools(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = ScriptedProvider((decision(risk="consequential"),))
        async with job(tmp_path / "run", provider=provider) as service:
            await invoke(service, "run", "run")
            await settled(service)
            assert service.status()["phase"] == "approval_required"
            assert not service.journal.actions()
            for method in ("resume", "pause", "run"):
                assert (await invoke(service, method, "deny-" + method))[
                    "code"
                ] == "request_denied"
            assert len(service.journal.reservations()) == 1
            prepared = service._prepared
            assert prepared is not None
            await service.host_approve(prepared.action.action_id)
            assert (
                len(service.journal.actions())
                == len(service.journal.reservations())
                == 1
            )
            with pytest.raises(ControlError):
                await service.host_approve(prepared.action.action_id)
            assert service.status()["steps"] == 1

    asyncio.run(scenario())


def test_command_limit_still_permits_status_and_stop(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with job(tmp_path / "run", max_commands=1) as service:
            await invoke(service, "observe", "one")
            with pytest.raises(BudgetExceeded):
                await invoke(service, "observe", "two")
            assert (await invoke(service, "status", "unmetered"))["phase"] == "ready"
            assert (await invoke(service, "pause", "stop"))["phase"] == "paused"
            assert (await invoke(service, "cancel", "cancel"))["phase"] == "cancelled"
            service.store.validate()

    asyncio.run(scenario())


@pytest.mark.parametrize("corrupt", ["counter", "steps", "command", "result"])
def test_job_accounting_corruption_rejected_on_reopen(
    tmp_path: Path, corrupt: str
) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        async with job(tmp_path / "run", backend=backend) as service:
            await invoke(service, "observe", "view")
        with sqlite3.connect(tmp_path / "run") as db:
            if corrupt in {"counter", "steps"}:
                state = json.loads(
                    db.execute("SELECT state_json FROM job").fetchone()[0]
                )
                state["revision" if corrupt == "counter" else "steps"] = (
                    0 if corrupt == "counter" else ["invented"]
                )
                db.execute("UPDATE job SET state_json=?", (json.dumps(state),))
            elif corrupt == "command":
                db.execute("DELETE FROM commands")
            else:
                db.execute("UPDATE commands SET result_json=NULL")
        with pytest.raises(ResumeError):
            async with job(tmp_path / "run", backend=backend):
                pass

    asyncio.run(scenario())


def test_rebinding_host_limits_or_provider_fails_closed(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with job(tmp_path / "run") as service:
            with pytest.raises(ResumeError):
                JobService(
                    service.journal,
                    service.backend,
                    fixture_operator(service.operator.target_id),
                    ScriptedProvider(()),
                    max_steps=100,
                )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "raw",
    [
        '{"method":"approve","request_id":"x"}',
        '{"method":"resume","request_id":"x","approved":true}',
        '{"method":"run","request_id":"x","model":"injected"}',
        '{"method":"action","request_id":"x","observation_id":"old"}',
    ],
)
def test_tool_arguments_cannot_supply_authority(raw: str) -> None:
    with pytest.raises(ValueError):
        Command.model_validate_json(raw)
