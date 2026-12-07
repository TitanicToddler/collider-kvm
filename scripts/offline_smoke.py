"""Run the installed smoke entry point with IP sockets disabled, as in CI."""

from pytest_socket import disable_socket

if __name__ == "__main__":
    # asyncio uses a local socketpair to wake its event loop; no IP is allowed.
    disable_socket(allow_unix_socket=True)

    from collider_kvm.evaluation.smoke import main

    raise SystemExit(main())
