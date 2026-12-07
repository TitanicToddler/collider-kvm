"""Private attribution to delivered simulator effects, never to exception classes alone."""

from types import CodeType

from collider_kvm.backends.simulator import SimulatorBackend
from collider_kvm.simulator.faults import FaultEngine, FaultHarness, FaultTrace
from collider_kvm.simulator.session import BrowserSession, SimulatorInfrastructureError
from collider_kvm.simulator.tasks import TaskEpisode

# Bind to the pinned adapter's actual raise sites, including a wrapped cause.
# A same-class/message exception raised by another operation is not this proof.
_CAPTURE_FRAME = BrowserSession._capture_frame.__code__
_AUTH_RECONNECT = FaultEngine.reconnect.__code__
_OBSERVE = SimulatorBackend.observe.__code__
_LIFECYCLE = TaskEpisode.service_lifecycle.__code__
_GRADE = TaskEpisode.grade.__code__
_OUTAGES = {"disconnect", "auth_expiry", "controller_crash"}


def _raised_at(error: BaseException, code: CodeType, message: str) -> bool:
    trace = error.__traceback__
    if trace is None or error.args != (message,):
        return False
    while trace.tb_next is not None:
        trace = trace.tb_next
    return trace.tb_frame.f_code is code


def active_outage(target: FaultHarness) -> FaultTrace | None:
    """A current logical injection cannot explain a dead page/driver or reset latch."""
    engine, session = target.engine, target._session
    if (
        session._faults is not engine
        or not engine._recoverable_outage
        or session.connected
        or session.closed
        or session.recovery_requires_reset
        or session.browser is None
        or not session.browser.is_connected()
        or session._page is None
        or session.page.is_closed()
    ):
        return None
    for event in reversed(engine.traces):
        if (
            event.kind in _OUTAGES
            and event.outcome == "completed"
            and event.error_kind is None
        ):
            if engine._auth_expired != (event.kind == "auth_expiry"):
                return None
            return event
    return None


def fault_for_error(
    target: FaultHarness, method: str, error: Exception, trace_start: int
) -> FaultTrace | None:
    """Identify the actual current effect and retain its event/sequence as evidence."""
    if method == "observe" and type(error) is SimulatorInfrastructureError:
        cause = error.__cause__
        session = target._session
        if (
            error.stage == "capture"
            and type(cause) is RuntimeError
            and _raised_at(
                cause,
                _CAPTURE_FRAME,
                "simulator screenshot failed its render challenge",
            )
            and session.available()
            and session.observation is None
            and session._next_native_png is None
        ):
            controller = target.engine.controller
            for fresh in target.engine.traces[trace_start:]:
                if (
                    fresh.kind == "stale_frame"
                    and fresh.phase == "before_observe"
                    and fresh.outcome == "completed"
                    and fresh.error_kind is None
                    and controller is not None
                    and fresh.controller_pid == controller.pid
                ):
                    return fresh
        return None

    if type(error) is not ConnectionError:
        return None
    event = active_outage(target)
    if event is None:
        return None
    if (
        method == "reconnect"
        and event.kind == "auth_expiry"
        and _raised_at(error, _AUTH_RECONNECT, "simulator connection unavailable")
    ):
        return event
    if method == "observe" and _raised_at(
        error, _OBSERVE, "simulator backend is disconnected"
    ):
        return event
    if (
        method == "send"
        and event.sequence > trace_start
        and _raised_at(error, _LIFECYCLE, "task lifecycle target is disconnected")
    ):
        return event
    if method == "grade" and _raised_at(
        error, _GRADE, "task grading target is disconnected"
    ):
        return event
    return None
