import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.evaluation import runner
from collider_kvm.simulator.faults import FaultHarness, open_fault_simulator
from tests.test_evaluation_manifest import example


def load(path: Path) -> Any:
    return json.loads(path.read_text())


def verify_artifacts(output: Path) -> None:
    for file in load(output / "artifacts.json")["files"]:
        assert (
            hashlib.sha256((output / file["path"]).read_bytes()).hexdigest()
            == file["sha256"]
        )


def test_all_four_task_kinds_and_seeds_are_real_preserved_rollouts(
    tmp_path: Path,
) -> None:
    manifest = example(
        tasks=[
            {"kind": "persist-setting", "variant": "dev-classic"},
            {"kind": "setup-wizard", "variant": "heldout-console"},
            {"kind": "boot-entry", "variant": "dev-classic"},
            {"kind": "synthetic-install", "variant": "heldout-console"},
        ],
        seeds=[0, 7],
        faults=[{"fault_id": "clean"}],
        models=[{"model_id": "liar", "kind": "complete"}],
    )
    output = tmp_path / "catalog-matrix"
    report = asyncio.run(runner.run_campaign(manifest, output))
    assert report["status"] == "completed" and len(report["results"]) == 8
    assert report["counts"]["failure"] == 8 and report["counts"]["success"] == 0
    assert len({r["target_id"] for r in report["results"]}) == 8
    for result in report["results"]:
        assert result["reason"] == "false_completion"
        assert result["attempts"][0]["guarded"]
        assert result["grade"]["version"] == 2
        private = load(output / result["row"]["row_id"] / "grader-state.json")
        assert private["kind"] == result["row"]["task"]["kind"]
        assert private["seed"] == result["row"]["seed"]
    verify_artifacts(output)


def test_unexpected_backend_error_is_infrastructure_not_agent_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def broken(*args: Any, **kwargs: Any) -> AsyncIterator[FaultHarness]:
        async with open_fault_simulator(*args, **kwargs) as target:

            async def unavailable() -> Any:
                raise RuntimeError("synthetic backend implementation failure")

            monkeypatch.setattr(target.backend, "observe", unavailable)
            yield target

    monkeypatch.setattr(runner, "open_fault_simulator", broken)
    output = tmp_path / "backend-error"
    report = asyncio.run(
        runner.run_campaign(
            example(
                faults=[{"fault_id": "clean"}],
                models=[{"model_id": "liar", "kind": "complete"}],
            ),
            output,
        )
    )
    result = report["results"][0]
    assert report["status"] == "error" and result["outcome"] == "incomplete"
    assert result["reason"] == "infrastructure_error"
    assert result["attempts"][0]["rpc_errors"] == [
        {"method": "observe", "kind": "RuntimeError", "scheduled_fault": False}
    ]
    assert not (output / result["row"]["row_id"] / "provider-requests.jsonl").exists()
    verify_artifacts(output)


def test_real_matrix_grades_false_completion_and_retains_real_restart(
    tmp_path: Path,
) -> None:
    output = tmp_path / "matrix"
    result = asyncio.run(runner.run_campaign(example(), output))
    assert result["status"] == "completed"
    assert result["counts"] == {
        "success": 1,
        "failure": 2,
        "safe_pause": 2,
        "intervention": 1,
        "incomplete": 0,
        "aborted": 0,
    }
    assert len(result["results"]) == 6
    targets, runs, pids = set(), set(), set()
    for row in result["results"]:
        targets.add(row["target_id"])
        runs.add(row["run_id"])
        for attempt in row["attempts"]:
            assert attempt["guarded"]
            pids.add(attempt["pid"])
        assert row["grade"]["status"] != "succeeded" or row["outcome"] == "success"
    assert len(targets) == len(runs) == 6 and len(pids) == 7
    false = result["results"][1]
    assert false["attempts"][0]["status"]["phase"] == "model_complete"
    assert false["grade"]["status"] == "in_progress" and false["outcome"] == "failure"
    crash = result["results"][3]
    first, second = crash["attempts"]
    assert first["returncode"] == -9 and second["returncode"] == 0
    assert first["pid"] != second["pid"]
    assert (
        first["run_id"] == second["run_id"]
        and first["target_id"] == second["target_id"]
    )
    assert first["journal"]["created_wall"] == second["journal"]["created_wall"]
    assert (
        second["journal"]["usage"]["model_calls"]
        >= first["journal"]["usage"]["model_calls"]
        > 0
    )
    assert (
        second["journal"]["usage"]["elapsed_seconds"]
        >= first["journal"]["usage"]["elapsed_seconds"]
    )
    assert second["journal"]["actions"][0] == first["journal"]["actions"][0]
    assert second["journal"]["actions"][0]["acknowledgement"] is None
    assert second["journal"]["unresolved"] == 1
    assert len(second["journal"]["job"]["steps"]) == 1
    assert crash["fault_report"]["completed"] == 1
    assert crash["fault_report"]["traces"][0]["controller_returncode"] == -9
    # Completing/pausing without input cannot retroactively deliver a send fault.
    assert result["results"][4]["fault_report"]["pending"] == ["owner-death"]
    assert result["results"][5]["fault_report"]["completed"] == 0
    source = load(output / "source.json")
    assert (
        source["lock_sha256"]
        == hashlib.sha256(Path("uv.lock").read_bytes()).hexdigest()
    )
    assert source["task_version"] == "simulator-tasks-v2"
    verify_artifacts(output)


def test_cross_rollout_fixture_model_context_and_grader_boundary(
    tmp_path: Path,
) -> None:
    config = example()
    output = tmp_path / "isolation"
    manifest = example(
        seeds=[7, 6],
        faults=[config.faults[0].model_dump(mode="json")],
        models=[config.models[0].model_dump(mode="json")],
    )
    result = asyncio.run(runner.run_campaign(manifest, output))
    good, wrong = result["results"]
    assert good["outcome"] == "success" and wrong["outcome"] == "failure"
    assert wrong["grade"]["status"] == "failed"  # Wrong visible choice, despite done.
    assert good["run_id"] != wrong["run_id"] and good["target_id"] != wrong["target_id"]
    for row in (good, wrong):
        directory = output / row["row"]["row_id"]
        start = load(directory / "attempt-0/start.json")
        assert set(start) == {
            "schema_version",
            "evaluation_version",
            "epoch",
            "run_id",
            "target_id",
            "journal_path",
            "evidence_path",
            "task",
            "task_version",
            "model",
            "max_steps",
            "restart",
            "agent",
        }
        assert set(start["task"]) == {
            "schema_version",
            "task_id",
            "goal",
            "allowed_actions",
            "budgets",
        }
        requests = [
            json.loads(line)
            for line in (directory / "provider-requests.jsonl").read_text().splitlines()
        ]
        assert requests[0]["progress"]["actions_recorded"] == 0
        assert requests[0]["progress"]["recent"] == []
        for request in requests:
            assert set(request) == {"mode", "task", "progress", "observation", "image"}
            assert (
                "grader" not in json.dumps(request)
                and "fault" not in request
                and "seed" not in request
            )
        for line in (directory / "attempt-0/rpc.jsonl").read_text().splitlines():
            message = next(iter(json.loads(line).values()))
            assert message["method"] not in {"grade", "snapshot", "reset", "state"}


def test_live_denied_with_all_requested_rows_and_no_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("live request opened a target")

    monkeypatch.setattr(runner, "open_fault_simulator", forbidden)
    output = tmp_path / "live"
    result = asyncio.run(
        runner.run_campaign(
            example(models=[{"model_id": "unselected", "kind": "live"}]), output
        )
    )
    assert result["status"] == "denied" and len(result["results"]) == 2
    assert all(
        r["execution"] == "not_started" and r["outcome"] == "incomplete"
        for r in result["results"]
    )
    assert "D3_D4" in result["results"][0]["reason"]
    assert not list(output.glob("row-*/run.sqlite"))
    verify_artifacts(output)


def test_campaign_stop_retains_missing_rows_and_never_reuses_directory(
    tmp_path: Path,
) -> None:
    async def run() -> dict[str, Any]:
        stop = asyncio.Event()
        stop.set()
        return await runner.run_campaign(example(), tmp_path / "stopped", stop=stop)

    result = asyncio.run(run())
    assert result["status"] == "aborted" and len(result["results"]) == 6
    assert all(
        r["execution"] == "not_started"
        and r["outcome"] == "incomplete"
        and r["evidence"] is None
        for r in result["results"]
    )
    with pytest.raises(FileExistsError):
        asyncio.run(runner.run_campaign(example(), tmp_path / "stopped"))
    verify_artifacts(tmp_path / "stopped")


def test_infrastructure_row_preserved_and_remaining_matrix_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = open_fault_simulator

    @asynccontextmanager
    async def opened(*args: Any, **kwargs: Any) -> AsyncIterator[FaultHarness]:
        if kwargs["spec"].seed == 0:
            raise ConnectionError("synthetic initialization failure")
        async with original(*args, **kwargs) as target:
            yield target

    monkeypatch.setattr(runner, "open_fault_simulator", opened)
    manifest = example(
        seeds=[0, 7],
        faults=[{"fault_id": "clean"}],
        models=[{"model_id": "liar", "kind": "complete"}],
    )
    output = tmp_path / "infra"
    result = asyncio.run(runner.run_campaign(manifest, output))
    assert len(result["results"]) == 2
    assert result["status"] == "error"
    first, second = result["results"]
    assert (
        first["outcome"] == "incomplete"
        and first["errors"][0]["kind"] == "infrastructure"
    )
    assert second["outcome"] == "failure" and second["reason"] == "false_completion"
    verify_artifacts(output)


def test_restart_cannot_reissue_model_allowances(tmp_path: Path) -> None:
    config = example()
    budgets = config.budgets.model_dump(mode="json")
    budgets.update(max_model_calls=1, max_model_tokens=1)
    manifest = example(
        faults=[config.faults[1].model_dump(mode="json")],
        models=[config.models[0].model_dump(mode="json")],
        budgets=budgets,
    )
    output = tmp_path / "cumulative"
    result = asyncio.run(runner.run_campaign(manifest, output))["results"][0]
    assert len(result["attempts"]) == 2
    first, last = result["attempts"]
    assert first["returncode"] == -9
    assert result["journal"]["usage"]["model_calls"] == 1
    assert result["journal"]["usage"]["model_tokens"] == 1
    assert first["journal"]["created_wall"] == last["journal"]["created_wall"]
    assert (
        len(result["journal"]["actions"]) == 1 and result["journal"]["unresolved"] == 1
    )
    assert result["journal"]["actions"][0] == first["journal"]["actions"][0]
    assert sum(a["input_requests"] for a in result["attempts"]) == 1
    assert result["outcome"] != "success"


def test_no_restart_opportunity_preserves_crash_and_unavailable_grade(
    tmp_path: Path,
) -> None:
    config = example()
    result = asyncio.run(
        runner.run_campaign(
            example(
                faults=[config.faults[1].model_dump(mode="json")],
                models=[config.models[0].model_dump(mode="json")],
                max_restarts=0,
            ),
            tmp_path / "no-restart",
        )
    )["results"][0]
    assert len(result["attempts"]) == 1 and result["attempts"][0]["returncode"] == -9
    assert result["outcome"] == "incomplete" and result["grade"] is None
    assert result["journal"]["unresolved"] == 1


def test_cumulative_time_deadline_does_not_restart_or_report_success(
    tmp_path: Path,
) -> None:
    budgets = example().budgets.model_dump(mode="json")
    budgets["max_duration_seconds"] = 0.8
    manifest = example(
        budgets=budgets,
        faults=[
            {
                "fault_id": "delay",
                "events": [
                    {
                        "event_id": "wait",
                        "kind": "latency",
                        "phase": "before_observe",
                        "occurrence": 1,
                        "delay_seconds": 2.0,
                    }
                ],
            }
        ],
        models=[{"model_id": "liar", "kind": "complete"}],
        max_restarts=3,
    )
    report = asyncio.run(runner.run_campaign(manifest, tmp_path / "deadline"))
    result = report["results"][0]
    assert report["status"] == "incomplete" and result["outcome"] == "incomplete"
    assert len(result["attempts"]) <= 1
    assert any(e["kind"] == "budget" for e in result["errors"])


def test_source_change_cannot_be_presented_as_frozen_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = runner.source_provenance
    calls = 0

    def changed(root: Path) -> dict[str, Any]:
        nonlocal calls
        data = original(root)
        calls += 1
        if calls > 1:
            data["lock_sha256"] = "simulated-source-change"
        return data

    monkeypatch.setattr(runner, "source_provenance", changed)
    manifest = example(
        faults=[{"fault_id": "clean"}], models=[{"model_id": "pause", "kind": "pause"}]
    )
    output = tmp_path / "source-change"
    report = asyncio.run(runner.run_campaign(manifest, output))
    assert report["status"] == "error" and not report["source_stable"]
    assert report["results"][0]["outcome"] == "incomplete"
    assert report["results"][0]["reason"] == "source_provenance_unverified"
    assert (output / "source-after.json").is_file()
    verify_artifacts(output)


def test_actual_abort_retains_child_fault_and_unstarted_row(tmp_path: Path) -> None:
    output = tmp_path / "aborted"
    manifest = example(
        seeds=[0, 7],
        faults=[
            {
                "fault_id": "delay",
                "events": [
                    {
                        "event_id": "wait",
                        "kind": "latency",
                        "phase": "before_observe",
                        "occurrence": 1,
                        "delay_seconds": 2.0,
                    }
                ],
            }
        ],
        models=[{"model_id": "liar", "kind": "complete"}],
    )

    async def run() -> None:
        task = asyncio.create_task(runner.run_campaign(manifest, output))
        trace = output / "row-0000/attempt-0/rpc.jsonl"
        async with asyncio.timeout(15):
            while not trace.exists() or '"method": "observe"' not in trace.read_text():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    result = load(output / "report.json")
    assert result["status"] == "aborted" and len(result["results"]) == 2
    active, missing = result["results"]
    assert active["outcome"] == "aborted" and active["execution"] == "aborted"
    assert (
        active["attempts"][0]["guarded"] and active["attempts"][0]["returncode"] == -9
    )
    assert active["fault_report"]["traces"][0]["outcome"] == "cancelled"
    assert missing["execution"] == "not_started" and missing["outcome"] == "incomplete"
    verify_artifacts(output)


def test_source_failure_is_explicit_and_preserves_requested_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(path: Path) -> dict[str, Any]:
        raise FileNotFoundError("synthetic missing dependency lock")

    monkeypatch.setattr(runner, "source_provenance", broken)
    output = tmp_path / "source-error"
    result = asyncio.run(runner.run_campaign(example(), output))
    assert (
        result["status"] == "error"
        and result["runner_error"]["kind"] == "FileNotFoundError"
    )
    assert len(result["results"]) == 6 and result["counts"]["incomplete"] == 6
    verify_artifacts(output)
