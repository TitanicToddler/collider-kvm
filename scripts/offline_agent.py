"""Socket-guarded offline CLI/MCP launcher; application imports follow the guard."""

from pytest_socket import disable_socket

disable_socket(allow_unix_socket=True)

from collider_kvm.interfaces.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
