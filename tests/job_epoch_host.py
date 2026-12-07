"""Guard-first distinct-process host controller for epoch handoff regressions."""

from pytest_socket import SocketBlockedError, disable_socket

disable_socket(allow_unix_socket=True)

import socket  # noqa: E402
import warnings  # noqa: E402

with warnings.catch_warnings(record=True):
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.socket(family)
        except SocketBlockedError:
            pass
        else:
            raise AssertionError("IP sockets enabled")

import json  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402

from collider_kvm.control import OperatorContext  # noqa: E402


def main() -> None:
    host = OperatorContext(
        target_id=sys.argv[1],
        phase="epoch host",
        resource="test fixture",
        nondestructive=False,
    )
    before = host.ledger.state()
    event = sys.argv[2]
    if event == "phase":
        host.set_phase(phase="changed host phase", resource="changed resource")
    elif event == "cycle":
        host.pause()
        host.resume()
    elif event in {"pause", "takeover", "cancel"}:
        getattr(host, event)()
    else:
        raise AssertionError(event)
    print(
        json.dumps(
            {
                "pid": os.getpid(),
                "guarded": True,
                "before": before,
                "after": host.ledger.state(),
            }
        )
    )
