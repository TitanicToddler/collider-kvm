"""A real controller child must honor the hold capability it receives."""

import asyncio

import pytest

from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import Action, ActionProposal, KeyPress
from collider_kvm.simulator import controller
from collider_kvm.simulator import session as session_module
from collider_kvm.simulator.controller import (
    ControllerProtocolError,
    Envelope,
    _PipeBackend,
    run_controller,
)
from collider_kvm.simulator.faults import FaultSchedule, open_fault_simulator
from tests.journal_helpers import journal_task


def test_actual_child_controller_honors_hold_longer_than_ordinary_rpc_timeout() -> None:
    async def scenario() -> None:
        async with open_fault_simulator(FaultSchedule(seed=0, events=())) as run:
            await run._session.page.evaluate("""() => {
                window.holdDown = null; window.holdUp = null;
                document.addEventListener('keydown', e => {
                    if(e.code === 'Enter') window.holdDown = performance.now();
                });
                document.addEventListener('keyup', e => {
                    if(e.code === 'Enter') window.holdUp = performance.now();
                });
            }""")
            assert (
                await run.backend.status()
            ).capabilities.max_key_hold_seconds == 299.0
            result = await asyncio.wait_for(
                run_controller(
                    run,
                    journal_task(),
                    (
                        ActionProposal(
                            operation=KeyPress(key="ENTER", hold_seconds=12.0),
                            timeout_seconds=15.0,
                            risk="low",
                        ),
                    ),
                ),
                25,
            )
            assert result.completed, result.diagnostics
            assert [ack.status for ack in result.acknowledgements] == ["accepted"]
            elapsed: float = await run._session.page.evaluate(
                "() => window.holdUp-window.holdDown"
            )
            assert elapsed >= 11_900
            assert not run._session.held_keys and await run.backend._input_idle()

    asyncio.run(scenario())


def test_cancelled_send_drains_its_own_action_reply_beyond_ordinary_rpc_limit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(controller, "RPC_TIMEOUT_SECONDS", 0.02)
        monkeypatch.setattr(session_module, "CLEANUP_TIMEOUT_SECONDS", 0.02)
        reader = asyncio.StreamReader()
        backend = _PipeBackend("hold-drain", reader)
        target = MockBackend(MockTarget())
        frame = await target.observe()
        action = Action(
            run_id="drain",
            action_id="input",
            target_id=frame.target_id,
            observation_id=frame.observation_id,
            connection_generation=frame.connection_generation,
            operation=KeyPress(key="ENTER"),
            risk="low",
            timeout_seconds=0.1,
        )
        pending = asyncio.create_task(backend.send(action))
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0.04)
        assert not pending.done()
        ack = await target.send(action)
        reader.feed_data(
            (
                Envelope(
                    epoch="hold-drain",
                    request_id=1,
                    method="reply",
                    payload=ack.model_dump_json(),
                ).model_dump_json()
                + "\n"
            ).encode()
        )
        with pytest.raises(asyncio.CancelledError):
            await pending
        reader.feed_data(
            (
                Envelope(
                    epoch="hold-drain",
                    request_id=2,
                    method="reply",
                    payload=(await target.status()).model_dump_json(),
                ).model_dump_json()
                + "\n"
            ).encode()
        )
        assert (await backend.status()).target_id == frame.target_id

    asyncio.run(scenario())
    frames = [
        Envelope.model_validate_json(line)
        for line in capsys.readouterr().out.splitlines()
    ]
    assert [(frame.request_id, frame.method) for frame in frames] == [
        (1, "send"),
        (2, "status"),
    ]


def test_lost_rpc_correlation_blocks_further_requests(
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def scenario() -> None:
        reader = asyncio.StreamReader()
        backend = _PipeBackend("mismatch", reader)
        reader.feed_data(
            (
                Envelope(
                    epoch="mismatch", request_id=99, method="reply"
                ).model_dump_json()
                + "\n"
            ).encode()
        )
        with pytest.raises(ControllerProtocolError, match="mismatch"):
            await backend.status()
        with pytest.raises(ControllerProtocolError, match="unavailable"):
            await backend.status()

    asyncio.run(scenario())
    assert len(capsys.readouterr().out.splitlines()) == 1
