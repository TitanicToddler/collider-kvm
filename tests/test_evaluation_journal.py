"""R6: reporting admits committed worker journals without inventing a run."""

import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.evaluation import runner
from collider_kvm.evaluation.worker import WorkerStart
from tests.journal_helpers import open_journal
from tests.test_evaluation_regressions import config
from tests.test_evaluation_runner import verify_artifacts


def database_files(database: Path) -> dict[str, bytes]:
    return {
        suffix: path.read_bytes()
        for suffix in ("", "-journal", "-wal", "-shm")
        if (path := Path(str(database) + suffix)).is_file()
    }


@pytest.mark.parametrize(
    "mode,code,status",
    [
        ("before-create", 71, "absent"),
        ("after-connect", 72, "incomplete"),
        ("before-first-commit", 73, "incomplete"),
        ("committed-no-job", 74, "available"),
    ],
)
def test_r6_real_worker_startup_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, code: int, status: str
) -> None:
    output = tmp_path / "campaign"
    database = output / "row-0000/run.sqlite"
    proof = tmp_path / "child.json"
    launch, evidence = asyncio.create_subprocess_exec, runner._journal_evidence
    before: list[dict[str, bytes]] = []

    async def intercepted(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if args[0] == sys.executable and any(
            isinstance(arg, str)
            and "from collider_kvm.evaluation.worker import main" in arg
            for arg in args
        ):
            return await launch(
                sys.executable,
                "-u",
                str(Path(__file__).with_name("evaluation_startup_child.py")),
                mode,
                str(proof),
                str(database),
                **kwargs,
            )
        return await launch(*args, **kwargs)

    def captured(start: WorkerStart) -> dict[str, Any] | None:
        if not before:
            before.append(database_files(database))
        return evidence(start)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", intercepted)
    monkeypatch.setattr(runner, "_journal_evidence", captured)
    report = asyncio.run(runner.run_campaign(config(max_restarts=3), output))
    row = report["results"][0]
    child = json.loads(proof.read_text())
    attempt = row["attempts"][0]
    assert report["source_stable"] and report["status"] == "error"
    assert row["outcome"] == "incomplete" and row["grade"] is None
    assert len(row["attempts"]) == 1  # Startup death earns no restart.
    assert attempt["guarded"] and attempt["returncode"] == code
    assert attempt["pid"] == child["pid"]
    assert child["blocked"] == ["AF_INET", "AF_INET6"]
    assert row["journal_status"] == attempt["journal_status"] == status
    if status == "available":
        original = child["run_visible_inside_child"]
        assert original and not child["connection_in_transaction"]
        assert row["journal"]["job"] is None
        assert row["journal"]["created_wall"] == original["created_wall"]
        assert attempt["journal"]["created_wall"] == original["created_wall"]
        for key, value in original["usage"].items():
            if key == "elapsed_seconds":
                assert row["journal"]["usage"][key] >= attempt["journal"]["usage"][key]
                assert attempt["journal"]["usage"][key] >= value
            else:
                assert row["journal"]["usage"][key] == value
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            state = json.loads(
                connection.execute("SELECT state_json FROM runs").fetchone()[0]
            )
            assert state["run_id"] == original["run_id"] == row["run_id"]
            assert state["target_id"] == original["target_id"] == row["target_id"]
    else:
        assert "journal" not in row and "journal" not in attempt
        assert not (database.parent / "attempt-0/after-journal.json").exists()
        assert database_files(database) == before[0]
        if status == "absent":
            assert not child["journal_exists"] and not database.exists()
        else:
            assert before[0] and database.exists()
            for suffix, data in before[0].items():
                assert (
                    proof.with_name(
                        "child.child-before" + suffix + ".sqlite"
                    ).read_bytes()
                    == data
                )
            if mode == "after-connect":
                assert child["journal_bytes"] == 0
                assert child["tables_visible_inside_child"] == []
                assert not child["connection_in_transaction"]
            else:
                assert child["connection_in_transaction"]
                assert child["run_visible_inside_child"]
                assert "-journal" in before[0]
    verify_artifacts(output)


def committed_start(database: Path) -> WorkerStart:
    with open_journal(database, retain_images=True, clock=time.time) as journal:
        state = journal.state()
    return WorkerStart(
        epoch="inspection",
        run_id=state.run_id,
        target_id=state.target_id,
        journal_path=str(database),
        evidence_path=str(database.parent),
        task=state.task,
        task_version=state.task_version,
        model=config().models[0],
        max_steps=3,
        restart=False,
    )


@pytest.mark.parametrize(
    "change,status",
    [
        ("foreign-application", "unavailable"),
        ("unsupported-version", "unavailable"),
        ("unexpected-schema", "unavailable"),
        ("corrupt-database", "unavailable"),
        ("missing-run", "incomplete"),
        ("invalid-run", "unavailable"),
        ("run_id", "unavailable"),
        ("target_id", "unavailable"),
        ("task_version", "unavailable"),
        ("task", "unavailable"),
        ("retain_images", "unavailable"),
    ],
)
def test_r6_rejected_evidence_never_enters_creating_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, status: str
) -> None:
    database = tmp_path / "run.sqlite"
    start = committed_start(database)
    with sqlite3.connect(database) as connection:
        if change == "foreign-application":
            connection.execute("PRAGMA application_id=1")
        elif change == "unsupported-version":
            connection.execute("PRAGMA user_version=99")
        elif change == "unexpected-schema":
            connection.execute("CREATE TABLE unrelated (value TEXT)")
        elif change == "missing-run":
            connection.execute("DELETE FROM runs")
        elif change == "invalid-run":
            connection.execute("UPDATE runs SET state_json='{}'")
        elif change != "corrupt-database":
            state = json.loads(
                connection.execute("SELECT state_json FROM runs").fetchone()[0]
            )
            if change == "retain_images":
                state[change] = False
            elif change == "task":
                state[change]["budgets"]["max_actions"] += 1
            else:
                state[change] += ":changed"
            connection.execute("UPDATE runs SET state_json=?", (json.dumps(state),))
    if change == "corrupt-database":
        database.write_bytes(b"not a SQLite database")
    before = database_files(database)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("collector invoked creating/migrating Journal API")

    monkeypatch.setattr(runner, "Journal", forbidden)
    with pytest.raises(runner.JournalEvidenceUnavailable) as caught:
        runner._journal_evidence(start)
    assert caught.value.status == status
    assert database_files(database) == before


@pytest.mark.parametrize("version", [1, 2, 3])
def test_r6_committed_supported_versions_keep_identity_without_job(
    tmp_path: Path, version: int
) -> None:
    database = tmp_path / "run.sqlite"
    start = committed_start(database)
    with sqlite3.connect(database) as connection:
        original = json.loads(
            connection.execute("SELECT state_json FROM runs").fetchone()[0]
        )
        if version < 3:
            connection.execute("DROP TABLE job")
            connection.execute("DROP TABLE commands")
        if version < 2:
            connection.execute("DROP TABLE recovery_state")
            connection.execute("DROP TABLE resolutions")
        connection.execute(f"PRAGMA user_version={version}")
    evidence = runner._journal_evidence(start)
    assert evidence is not None and evidence["job"] is None
    assert evidence["created_wall"] == original["created_wall"]
    for key, value in original["usage"].items():
        if key == "elapsed_seconds":
            assert evidence["usage"][key] >= value
        else:
            assert evidence["usage"][key] == value
