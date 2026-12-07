"""Offline comparison entry point; IP guard must precede application imports."""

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
            raise AssertionError("paired parent IP guard absent")

from collider_kvm.evaluation.paired import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
