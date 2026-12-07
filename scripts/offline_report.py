"""Read-only report CLI with explicit pre-application IPv4/IPv6 guard proofs."""

import socket
import warnings

from pytest_socket import SocketBlockedError, disable_socket

disable_socket(allow_unix_socket=True)
with warnings.catch_warnings(record=True):
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.socket(family)
        except SocketBlockedError:
            pass
        else:
            raise AssertionError("report parent IP guard absent")

from collider_kvm.evaluation.reporting import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
