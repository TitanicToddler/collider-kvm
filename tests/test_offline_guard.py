import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _run_import_probe(
    directory: Path, *, entrypoint: str, module_source: str
) -> subprocess.CompletedProcess[str]:
    """Import a probe app through the real smoke wrapper or pytest collection."""
    package = directory / "collider_kvm"
    evaluation = package / "evaluation"
    evaluation.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (evaluation / "__init__.py").write_text("")
    module_name = entrypoint if entrypoint != "collection" else "smoke"
    module = evaluation / f"{module_name}.py"
    if entrypoint == "agent":
        interfaces = package / "interfaces"
        interfaces.mkdir()
        (interfaces / "__init__.py").write_text("")
        module = interfaces / "cli.py"
    module.write_text(module_source + "\ndef main():\n    return 0\n")

    if entrypoint != "collection":
        command = [sys.executable, str(_ROOT / "scripts" / f"offline_{module_name}.py")]
    else:
        tests = directory / "tests"
        tests.mkdir()
        (directory / "pyproject.toml").write_bytes(
            (_ROOT / "pyproject.toml").read_bytes()
        )
        (tests / "conftest.py").write_bytes(
            (_ROOT / "tests" / "conftest.py").read_bytes()
        )
        (tests / "test_probe.py").write_text(
            "from collider_kvm.evaluation import smoke\n"
            "def test_imported():\n    assert smoke.main() == 0\n"
        )
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "socket",
            "--collect-only",
            "-q",
        ]

    # Child interpreters do not inherit the parent's monkeypatch. Each entrypoint
    # must activate its own guard before importing this fresh application module.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTEST_", "PYTHON"))
    }
    env.update(PYTHONPATH=str(directory), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    return subprocess.run(
        command,
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    "entrypoint",
    [
        "smoke",
        "simulator_smoke",
        "task_smoke",
        "recovery_demo",
        "agent_demo",
        "agent",
        "collection",
    ],
)
@pytest.mark.parametrize("family", ["AF_INET", "AF_INET6"])
def test_ip_socket_is_blocked_during_application_import(
    tmp_path: Path, entrypoint: str, family: str
) -> None:
    result = _run_import_probe(
        tmp_path,
        entrypoint=entrypoint,
        module_source=(
            "import socket\n"
            f"with socket.socket(socket.{family}, socket.SOCK_STREAM):\n    pass\n"
        ),
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "SocketBlockedError" in output
    module_name = (
        "smoke"
        if entrypoint == "collection"
        else "cli"
        if entrypoint == "agent"
        else entrypoint
    )
    assert f"{module_name}.py" in output


@pytest.mark.parametrize(
    "entrypoint",
    [
        "smoke",
        "simulator_smoke",
        "task_smoke",
        "recovery_demo",
        "agent_demo",
        "agent",
        "collection",
    ],
)
def test_unix_socketpair_and_asyncio_work_during_application_import(
    tmp_path: Path, entrypoint: str
) -> None:
    result = _run_import_probe(
        tmp_path,
        entrypoint=entrypoint,
        module_source=(
            "import asyncio\n"
            "import socket\n"
            "left, right = socket.socketpair(socket.AF_UNIX)\n"
            "with left, right:\n"
            "    left.sendall(b'ok')\n"
            "    assert right.recv(2) == b'ok'\n"
            "async def ready():\n    return 'ready'\n"
            "assert asyncio.run(ready()) == 'ready'\n"
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
