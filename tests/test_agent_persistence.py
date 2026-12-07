"""Schema 2 migration and persistent interruption accounting are fail closed."""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from collider_kvm.agent.fake import ScriptedProvider
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.journal.models import ResumeError
from collider_kvm.runtime.job import Command, JobService
from tests.agent_helpers import decision, invoke, job, settled
from tests.journal_helpers import open_journal
from tests.runtime_helpers import fixture_operator
from tests.test_journal_crashes import configuration, start, stop, wait_barrier


def v2(path: Path) -> None:
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE commands")
        db.execute("DROP TABLE job")
        db.execute("PRAGMA user_version=2")


def test_sigkill_during_v2_migration_rolls_back_both_new_tables(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = configuration(tmp_path, "migrate_jobs")
        with config.open() as journal:
            original = journal.state()
        v2(Path(config.path))
        process = await start(config)
        try:
            await wait_barrier(process, "migrate_jobs")
        finally:
            await stop(process)
        with sqlite3.connect(config.path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 2
            assert not db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('job','commands')"
            ).fetchall()
        with config.open() as journal:
            assert journal.state().checkpoint == original.checkpoint
            assert journal._db.execute("PRAGMA user_version").fetchone()[0] == 3

    asyncio.run(scenario())


def test_prior_evidence_journal_is_not_given_invented_loop_budget_history(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        with open_journal(tmp_path / "run") as journal:
            from collider_kvm.journal.models import Resources

            journal.reserve_model("original-preloop", Resources())
        v2(tmp_path / "run")
        with open_journal(tmp_path / "run") as journal:
            backend = MockBackend(MockTarget(), target_id=journal.state().target_id)
            with pytest.raises(ResumeError, match="pre-loop journal"):
                JobService(
                    journal,
                    backend,
                    fixture_operator(journal.state().target_id),
                    ScriptedProvider(()),
                )

    asyncio.run(scenario())


def test_reopening_live_phase_requires_reconciliation_not_new_run(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        async with job(tmp_path / "run", backend=backend) as service:
            service.store.reserve_step()
        async with job(tmp_path / "run", backend=backend) as reopened:
            assert reopened.status()["phase"] == "interrupted"
            assert reopened.status()["steps"] == 1
            assert (await invoke(reopened, "run", "new-run"))[
                "code"
            ] == "request_denied"
            # Ordinary mock video cannot attest recovery liveness.
            result = await invoke(reopened, "resume", "resume")
            assert result["phase"] in {"operator_required", "exhausted"}
            assert not reopened.journal.actions()

    asyncio.run(scenario())


def test_reopened_approval_handle_never_becomes_generic_resume(tmp_path: Path) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        provider = ScriptedProvider((decision(risk="consequential"),))
        async with job(tmp_path / "run", backend=backend, provider=provider) as service:
            await invoke(service, "run", "run")
            await settled(service)
            assert service.status()["phase"] == "approval_required"
        async with job(
            tmp_path / "run", backend=backend, provider=provider
        ) as reopened:
            assert reopened.status()["phase"] == "operator_required"
            assert (await invoke(reopened, "resume", "resume"))[
                "code"
            ] == "request_denied"
            assert not reopened.journal.actions()

    asyncio.run(scenario())


@pytest.mark.parametrize("corrupt", ["accounting", "foreign_table"])
def test_rejected_v2_validation_rolls_back_job_migration(
    tmp_path: Path, corrupt: str
) -> None:
    path = tmp_path / "old.sqlite"
    with open_journal(path):
        pass
    v2(path)
    with sqlite3.connect(path) as db:
        if corrupt == "foreign_table":
            db.execute("CREATE TABLE unexpected(value TEXT)")
        else:
            state = json.loads(db.execute("SELECT state_json FROM runs").fetchone()[0])
            state["usage"]["actions"] = 1
            db.execute("UPDATE runs SET state_json=?", (json.dumps(state),))
        original = db.execute("SELECT * FROM runs").fetchall()
    with pytest.raises(ResumeError):
        open_journal(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert not db.execute(
            "SELECT name FROM sqlite_schema WHERE name IN ('job','commands')"
        ).fetchall()
        assert db.execute("SELECT * FROM runs").fetchall() == original


def test_incomplete_request_stays_consumed_after_reopen(tmp_path: Path) -> None:
    async def scenario() -> None:
        backend = MockBackend(MockTarget())
        command = Command(method="run", request_id="interrupted-command")
        async with job(tmp_path / "run", backend=backend) as service:
            assert (
                service.store.reserve_command(
                    command.request_id, command.method, command.model_dump_json()
                )
                is None
            )
        async with job(tmp_path / "run", backend=backend) as reopened:
            assert (await reopened.command(command))["code"] == "request_incomplete"
            assert not reopened.journal.actions() and reopened._task is None

    asyncio.run(scenario())
