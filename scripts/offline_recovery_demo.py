"""Explicit synthetic recovery demonstration; not a paid-model benchmark."""

from pytest_socket import disable_socket

disable_socket(allow_unix_socket=True)

from collider_kvm.evaluation.recovery_demo import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
