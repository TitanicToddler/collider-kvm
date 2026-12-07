"""Run actual Chromium/fixture smoke with Python IP sockets blocked at import."""

from pytest_socket import disable_socket

if __name__ == "__main__":
    disable_socket(allow_unix_socket=True)

    from collider_kvm.evaluation.simulator_smoke import main

    raise SystemExit(main())
