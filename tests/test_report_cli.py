"""Actual CLI admission rejects ambiguous or blocking specs before generation."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from collider_kvm.evaluation.report_privacy import MAX_SPEC_BYTES
from tests.test_reporting import snapshot, source, spec, write

BOOTSTRAP = """from pytest_socket import SocketBlockedError, disable_socket
disable_socket(allow_unix_socket=True)
import json, os, runpy, socket, sys, warnings
from pathlib import Path
blocked=[]
with warnings.catch_warnings(record=True):
    for family in (socket.AF_INET, socket.AF_INET6):
        try: socket.socket(family)
        except SocketBlockedError: blocked.append(family.name)
        else: raise AssertionError("child IP guard absent")
guard=Path(sys.argv.pop(1)); forbid=sys.argv.pop(1)=="forbid"
proof={"pid":os.getpid(),"python":sys.version.split()[0],"blocked":blocked,"before_app_imports":True,"generation_attempts":0 if forbid else None}
guard.write_text(json.dumps(proof))
import sqlite3
def denied(*args,**kwargs): raise AssertionError("unexpected source evaluation/SQLite")
sqlite3.connect=denied
if forbid:
    from collider_kvm.evaluation import reporting
    def generation_denied(*args,**kwargs):
        proof["generation_attempts"]+=1
        guard.write_text(json.dumps(proof))
        raise AssertionError("unexpected report generation")
    reporting.generate_report=generation_denied
runpy.run_path("scripts/offline_report.py",run_name="__main__")
"""


def cli(
    tmp_path: Path, specification: Path, *, forbid: bool
) -> subprocess.CompletedProcess[str]:
    wrapper = tmp_path / "guarded_cli.py"
    wrapper.write_text(BOOTSTRAP)
    guard = tmp_path / "child-guard.json"
    command = [
        sys.executable,
        str(wrapper),
        str(guard),
        "forbid" if forbid else "allow",
        str(specification),
        "--root",
        str(tmp_path / "evidence"),
        "--output",
        str(tmp_path / "out"),
    ]
    started = time.monotonic()
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=5, check=False
    )
    (tmp_path / "stdout.log").write_text(result.stdout)
    (tmp_path / "stderr.log").write_text(result.stderr)
    write(
        tmp_path / "process.json",
        {
            "argv": command,
            "exit": result.returncode,
            "elapsed_monotonic_seconds": time.monotonic() - started,
            "guard": json.loads(guard.read_text()),
        },
    )
    proof = json.loads(guard.read_text())
    assert proof["blocked"] == ["AF_INET", "AF_INET6"] and proof["before_app_imports"]
    if forbid:
        assert proof["generation_attempts"] == 0
    return result


@pytest.mark.parametrize(
    "case",
    [
        "duplicate-privacy",
        "nested-duplicate",
        "deep-malformed",
        "deep-balanced",
        "nan",
        "infinity",
        "overflow",
        "fifo",
        "directory",
        "leaf-symlink",
        "parent-symlink",
        "oversized",
        "strict-boolean",
        "unknown-key",
    ],
)
def test_invalid_specs_fail_generically_without_source_evaluation(
    tmp_path: Path, case: str
) -> None:
    path = tmp_path / "CLISecret42-spec.json"
    if case == "duplicate-privacy":
        path.write_text('{"privacy":{"literals":["CLISecret42"]},"privacy":{}}')
    elif case == "nested-duplicate":
        path.write_text('{"privacy":{"literals":["CLISecret42"],"literals":[]}}')
    elif case == "deep-malformed":
        path.write_text("[" * 200000)
        assert path.stat().st_size == 200000 < MAX_SPEC_BYTES
    elif case == "deep-balanced":
        path.write_text(
            '{"privacy":{"literals":'
            + "[" * 200000
            + '"CLISecret42-Private-Dat"'
            + "]" * 200000
            + "}}"
        )
        assert path.stat().st_size == 400050 < MAX_SPEC_BYTES
    elif case in {"nan", "infinity", "overflow"}:
        value = {"nan": "NaN", "infinity": "Infinity", "overflow": "1e999"}[case]
        path.write_text('{"privacy":{"literals":[' + value + "]}}")
    elif case == "fifo":
        os.mkfifo(path)
    elif case == "directory":
        path.mkdir()
    elif case == "leaf-symlink":
        target = tmp_path / "original.json"
        target.write_text("{}")
        path.symlink_to(target)
    elif case == "parent-symlink":
        original = tmp_path / "original"
        original.mkdir()
        (original / "spec.json").write_text("{}")
        (tmp_path / "alias").symlink_to(original, target_is_directory=True)
        path = tmp_path / "alias/spec.json"
    elif case == "oversized":
        with path.open("wb") as stream:
            stream.truncate(MAX_SPEC_BYTES + 1)
    elif case == "strict-boolean":
        path.write_text('{"privacy":{"private_evidence_links":"false"}}')
    else:
        path.write_text('{"privacy":{},"CLISecret42":true}')
    result = cli(tmp_path, path, forbid=True)
    assert result.returncode == 2
    assert json.loads(result.stdout) == {
        "report": "not_generated",
        "reason": "invalid_or_unavailable_input_or_destination",
    }
    assert "CLISecret42" not in result.stdout + result.stderr
    assert str(path) not in result.stdout + result.stderr
    if case in {"deep-malformed", "deep-balanced"}:
        assert result.stderr == ""
    assert not (tmp_path / "out").exists()


def test_valid_private_spec_outside_evidence_root_redacts_every_output(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "evidence"
    directory, raw = source(evidence)
    secret = "CLISecret42"
    raw["results"][0]["reason"] = secret
    write(directory / "report.json", raw)
    before = snapshot(directory)
    private = tmp_path / "Private settings α"
    private.mkdir()
    path = private / "report settings.json"
    path.write_text(spec(literals=[secret]).model_dump_json())
    result = cli(tmp_path, path, forbid=False)
    assert (
        result.returncode == 0
        and json.loads(result.stdout)["report"] == "generated_private"
    )
    assert "CLISecret42" not in result.stdout + result.stderr
    assert len(list((tmp_path / "out").iterdir())) == 4
    for output in (tmp_path / "out").iterdir():
        assert secret not in output.read_text()
    assert snapshot(directory) == before
