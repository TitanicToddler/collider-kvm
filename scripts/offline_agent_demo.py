"""Run the offline agent demonstration with IP sockets blocked before imports."""

from pytest_socket import disable_socket

disable_socket(allow_unix_socket=True)

from collider_kvm.evaluation.agent_demo import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
