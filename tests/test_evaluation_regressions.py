"""R1-R6: causal failure evidence, rather than historical-fault whitelists."""

import asyncio
import hashlib
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.evaluation import cli, runner
from collider_kvm.evaluation.manifest import EvaluationManifest
from collider_kvm.simulator.faults import FaultHarness, open_fault_simulator
from collider_kvm.simulator.session import SimulatorInfrastructureError
from tests.test_evaluation_runner import verify_artifacts


def config(**changes: Any) -> EvaluationManifest:
    data = json.loads(Path("examples/offline-evaluation.json").read_text())
    script = data["models"][0]
    script["actions"].insert(
        0, {"operation": {"kind": "key_press", "key": "TAB"}, "risk": "low"}
    )
    data.update(faults=[{"fault_id": "clean"}], models=[script], max_restarts=1)
    data.update(changes)
    return EvaluationManifest.model_validate_json(json.dumps(data))


def fault(kind: str, phase: str, occurrence: int = 1, **extra: Any) -> dict[str, Any]:
    return {
        "fault_id": kind.replace("_", "-"),
        "events": [
            {
                "event_id": "event",
                "kind": kind,
                "phase": phase,
                "occurrence": occurrence,
                **extra,
            }
        ],
    }


def run(output: Path, **changes: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    report = asyncio.run(runner.run_campaign(config(**changes), output))
    verify_artifacts(output)
    assert report["source_stable"]
    return report, report["results"][0]


def rpc_errors(row: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for attempt in row["attempts"] for e in attempt["rpc_errors"]]


@pytest.mark.parametrize(
    "kind,phase,occurrence",
    [
        ("stale_frame", "before_observe", 2),
        ("auth_expiry", "before_apply", 1),
        ("auth_expiry", "after_apply", 1),
    ],
)
def test_r1_delivered_stale_and_active_auth_are_fault_effects(
    tmp_path: Path, kind: str, phase: str, occurrence: int
) -> None:
    report, row = run(tmp_path / "campaign", faults=[fault(kind, phase, occurrence)])
    assert row["fault_report"]["completed"] == 1
    assert not row["fault_report"]["pending"] and rpc_errors(row)
    assert report["status"] == "completed"
    assert all(error["scheduled_fault"] for error in rpc_errors(row))
    assert row["outcome"] != "success"
    if kind == "auth_expiry":
        assert row["attempts"][-1]["status"]["phase"] == "exhausted"
        assert row["grade"] is None and row["outcome"] == "incomplete"
        assert all(e["fault_event_id"] == "event" for e in rpc_errors(row))


@pytest.mark.parametrize(
    "mode",
    [
        "capture-after-latency",
        "connection-after-latency",
        "capture-after-consumed-stale",
        "connection-after-recovered-auth",
        "connection-during-active-auth",
    ],
)
def test_r1_unrelated_same_class_errors_are_still_infrastructure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    @asynccontextmanager
    async def opened(*args: Any, **kwargs: Any) -> AsyncIterator[FaultHarness]:
        async with open_fault_simulator(*args, **kwargs) as target:
            observe, reconnect = target.backend.observe, target.backend._reconnect
            if mode.endswith("auth"):

                async def recovered(*, refresh_auth: bool = False) -> None:
                    if mode == "connection-after-recovered-auth":
                        await reconnect(refresh_auth=True)
                        assert not target.engine._recoverable_outage
                    else:
                        assert target.engine._auth_expired
                    raise ConnectionError("simulator connection unavailable")

                monkeypatch.setattr(target.backend, "_reconnect", recovered)
            else:

                async def broken() -> Any:
                    try:
                        value = await observe()
                    except SimulatorInfrastructureError:
                        if mode != "capture-after-consumed-stale":
                            raise
                        value = await observe()  # The injected stale frame is consumed.
                    if target.engine.report().completed:
                        if mode == "connection-after-latency":
                            raise ConnectionError("simulator connection unavailable")
                        if mode == "capture-after-consumed-stale":
                            try:
                                raise RuntimeError(
                                    "simulator screenshot failed its render challenge"
                                )
                            except RuntimeError as unrelated:
                                raise SimulatorInfrastructureError(
                                    "capture"
                                ) from unrelated
                        raise SimulatorInfrastructureError("capture") from RuntimeError(
                            "synthetic unrelated capture failure"
                        )
                    return value

                monkeypatch.setattr(target.backend, "observe", broken)
            yield target

    monkeypatch.setattr(runner, "open_fault_simulator", opened)
    event = (
        fault("auth_expiry", "after_apply")
        if mode.endswith("auth")
        else fault("stale_frame", "before_observe", 2)
        if mode.endswith("stale")
        else fault("latency", "before_observe", delay_seconds=0.01)
    )
    report, row = run(tmp_path / "campaign", faults=[event])
    assert row["fault_report"]["completed"] == 1
    assert report["status"] == "error" and row["outcome"] == "incomplete"
    assert any(not e["scheduled_fault"] for e in rpc_errors(row))


@pytest.mark.parametrize("second", [False, True])
def test_r2_unrelated_worker_death_never_uses_historical_crash_or_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: bool
) -> None:
    launch = asyncio.create_subprocess_exec
    pids: list[int] = []

    async def intercepted(*args: Any, **kwargs: Any) -> Any:
        process = await launch(*args, **kwargs)
        if args[0] == sys.executable and any(
            isinstance(a, str)
            and "from collider_kvm.evaluation.worker import main" in a
            for a in args
        ):
            pids.append(process.pid)
            if len(pids) >= (2 if second else 1):
                assert process.stdout is not None
                read = process.stdout.readline

                async def killed() -> bytes:
                    line: bytes = await read()
                    if line and json.loads(line).get("method") == "ready":
                        process.kill()
                        await process.wait()
                    return line

                monkeypatch.setattr(process.stdout, "readline", killed)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", intercepted)
    report, row = run(
        tmp_path / "campaign",
        faults=[fault("controller_crash", "after_apply")]
        if second
        else [{"fault_id": "clean"}],
        max_restarts=3,
    )
    assert all(a["guarded"] for a in row["attempts"])
    assert report["status"] == "error" and row["outcome"] == "incomplete"
    assert len(pids) == (2 if second else 1)
    assert any(e["kind"] == "infrastructure" for e in row["errors"])
    if second:
        assert row["fault_report"]["traces"][0]["controller_pid"] == pids[0]
        assert row["attempts"][-1]["pid"] != pids[0]
        assert (
            row["journal"]["actions"][0] == row["attempts"][0]["journal"]["actions"][0]
        )


@pytest.mark.parametrize("condition", ["clean", "latency", "crash"])
def test_r3_unexpected_page_loss_is_infrastructure_even_after_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    @asynccontextmanager
    async def opened(*args: Any, **kwargs: Any) -> AsyncIterator[FaultHarness]:
        async with open_fault_simulator(*args, **kwargs) as target:
            assert target.episode is not None
            grade = target.episode.grade

            async def lost() -> Any:
                await target._session.page.close()
                return await grade()

            monkeypatch.setattr(target.episode, "grade", lost)
            yield target

    monkeypatch.setattr(runner, "open_fault_simulator", opened)
    selected = (
        fault("controller_crash", "after_apply")
        if condition == "crash"
        else fault("latency", "before_observe", delay_seconds=0.01)
        if condition == "latency"
        else {"fault_id": "clean"}
    )
    output = tmp_path / "campaign"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        config(faults=[selected], max_restarts=0).model_dump_json()
    )
    monkeypatch.setattr(
        sys, "argv", ["evaluate", str(manifest_path), "--output", str(output)]
    )
    exit_code = cli.main()
    (tmp_path / "cli-exit.json").write_text(json.dumps({"exit": exit_code}))
    assert exit_code == 2
    report = json.loads((output / "report.json").read_text())
    verify_artifacts(output)
    row = report["results"][0]
    assert row["grade"] is None and row["outcome"] == "incomplete"
    assert report["status"] == "error"
    assert any(e["kind"] == "infrastructure" for e in row["errors"])


def test_r3_known_logical_crash_outage_keeps_incomplete_without_infrastructure(
    tmp_path: Path,
) -> None:
    report, row = run(
        tmp_path / "campaign",
        faults=[fault("controller_crash", "after_apply")],
        max_restarts=0,
    )
    assert report["status"] == "completed" and row["outcome"] == "incomplete"
    assert row["grade"] is None and row["attempts"][0]["returncode"] == -9
    assert not any(e["kind"] == "infrastructure" for e in row["errors"])
    assert row["journal"]["unresolved"] == 1


def test_r4_actual_unreadable_manifest_retains_original_error_and_exit2(
    tmp_path: Path,
) -> None:
    source, output = tmp_path / "private.json", tmp_path / "admission"
    source.write_text("{}")
    source.chmod(0)
    try:
        done = subprocess.run(
            [
                sys.executable,
                "scripts/offline_evaluation.py",
                str(source),
                "--output",
                str(output),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        source.chmod(0o600)
    (tmp_path / "cli.stdout").write_text(done.stdout)
    (tmp_path / "cli.stderr").write_text(done.stderr)
    assert done.returncode == 2 and not done.stderr
    admission = json.loads((output / "admission-error.json").read_text())
    assert (
        admission["exception"] == "PermissionError"
        and admission["manifest_sha256"] is None
    )


def test_r4_parse_failure_hashes_already_read_bytes_without_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, output = tmp_path / "bad.json", tmp_path / "admission"
    raw = b'{"experiment_id":'
    source.write_bytes(raw)
    read = Path.read_bytes
    calls = 0

    def once(path: Path) -> bytes:
        nonlocal calls
        if path == source:
            calls += 1
            if calls > 1:
                raise PermissionError("synthetic later read denied")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", once)
    monkeypatch.setattr(sys, "argv", ["evaluate", str(source), "--output", str(output)])
    assert cli.main() == 2 and calls == 1
    assert (
        json.loads((output / "admission-error.json").read_text())["manifest_sha256"]
        == hashlib.sha256(raw).hexdigest()
    )


def install_stub(monkeypatch: pytest.MonkeyPatch, proof: Path, hang: bool) -> None:
    code = (
        "from pytest_socket import disable_socket, SocketBlockedError; disable_socket(allow_unix_socket=True)\nimport socket, json, sys, time, warnings\nfrom pathlib import Path\nblocked=[]\nwith warnings.catch_warnings(record=True):\n for f in (socket.AF_INET,socket.AF_INET6):\n  try: socket.socket(f)\n  except SocketBlockedError: blocked.append(f.name)\n  else: raise AssertionError('child IP guard absent')\nPath("
        + repr(str(proof))
        + ").write_text(json.dumps({'blocked':blocked,'application_imports':False}))\nsys.stdin.buffer.readline()\n"
        + ("time.sleep(40)\n" if hang else "sys.exit(1)\n")
    )
    launch = asyncio.create_subprocess_exec

    async def substituted(*args: Any, **kwargs: Any) -> Any:
        if args[0] == sys.executable and any(
            isinstance(a, str)
            and "from collider_kvm.evaluation.worker import main" in a
            for a in args
        ):
            return await launch(sys.executable, "-u", "-c", code, **kwargs)
        return await launch(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", substituted)


@pytest.mark.parametrize("budget_expiry", [False, True])
def test_r5_idle_stall_and_actual_deadline_are_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget_expiry: bool
) -> None:
    proof = tmp_path / "child-guard.json"
    install_stub(monkeypatch, proof, True)
    if not budget_expiry:
        monkeypatch.setattr(runner, "CHILD_IDLE_TIMEOUT_SECONDS", 1.5, raising=False)
    budgets = config().budgets.model_dump(mode="json")
    budgets["max_duration_seconds"] = 2.0 if budget_expiry else 45.0
    report, row = run(tmp_path / "campaign", budgets=budgets)
    assert json.loads(proof.read_text())["blocked"] == ["AF_INET", "AF_INET6"]
    assert len(row["attempts"]) == 1 and not row["attempts"][0]["guarded"]
    assert row["outcome"] == "incomplete"
    assert report["status"] == ("incomplete" if budget_expiry else "error")
    assert any(
        e["kind"] == ("budget" if budget_expiry else "infrastructure")
        for e in row["errors"]
    )
    assert not (tmp_path / "campaign/row-0000/run.sqlite").exists()


def test_r6_failed_child_does_not_manufacture_absent_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proof = tmp_path / "child-guard.json"
    install_stub(monkeypatch, proof, False)
    report, row = run(tmp_path / "campaign")
    assert json.loads(proof.read_text())["blocked"] == ["AF_INET", "AF_INET6"]
    assert report["status"] == "error" and row["attempts"][0]["returncode"] == 1
    assert not (tmp_path / "campaign/row-0000/run.sqlite").exists()
    assert "journal" not in row and row["journal_status"] == "absent"
    assert row["attempts"][0]["journal_status"] == "absent"


@pytest.mark.parametrize(
    "event",
    [
        {"fault_id": "clean"},
        fault("transport_failure", "before_apply"),
        fault("transport_failure", "after_apply"),
        fault("disconnect", "before_apply"),
        fault("disconnect", "after_apply"),
        fault("auth_expiry", "before_apply"),
        fault("auth_expiry", "after_apply"),
        fault("controller_crash", "before_apply"),
        fault("controller_crash", "after_apply"),
        fault("stale_frame", "before_observe", 2),
        fault("latency", "after_apply", delay_seconds=0.01),
        fault("drop_key_release", "before_apply", operation="key_press"),
        fault(
            "resolution",
            "before_observe",
            geometry={
                "native": {"width": 1280, "height": 960},
                "preview": {"width": 320, "height": 240},
            },
        ),
    ],
)
def test_r1_all_eight_fault_kinds_and_clean_have_honest_noninfrastructure_results(
    tmp_path: Path, event: dict[str, Any]
) -> None:
    report, row = run(tmp_path / "campaign", faults=[event])
    assert report["status"] == "completed"
    assert all(a["guarded"] for a in row["attempts"])
    assert all(e["scheduled_fault"] for e in rpc_errors(row))
    assert row["fault_report"]["completed"] == len(event.get("events", []))
    assert not row["fault_report"]["pending"]
    if row["outcome"] == "success":
        assert row["grade"]["status"] == "succeeded"
    if event["fault_id"] == "controller-crash":
        first, last = row["attempts"]
        trace = row["fault_report"]["traces"][0]
        assert trace["controller_pid"] == first["pid"] != last["pid"]
        assert trace["controller_returncode"] == first["returncode"] == -9
        assert first["journal"]["actions"][0] == row["journal"]["actions"][0]
        assert first["journal"]["created_wall"] == row["journal"]["created_wall"]
        assert (
            first["journal"]["usage"]["model_calls"]
            <= row["journal"]["usage"]["model_calls"]
        )
