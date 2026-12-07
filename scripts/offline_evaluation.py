"""Run an evaluation with the IP guard active before application imports."""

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
            raise AssertionError("evaluation parent IP guard absent")

from collider_kvm.evaluation.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
