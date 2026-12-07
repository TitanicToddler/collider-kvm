"""Activate the offline guard before importing the task smoke application."""

from pytest_socket import disable_socket

disable_socket(allow_unix_socket=True)

from collider_kvm.evaluation.task_smoke import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
