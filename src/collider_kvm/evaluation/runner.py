"""Reusable sequential experiment runner with a separate, evaluator-owned grader."""

from __future__ import annotations

import asyncio
import hashlib
import json
import platform
import signal
import sqlite3
import subprocess
import sys
import traceback
from contextlib import closing
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from collider_kvm.agent.planning import json_object
from collider_kvm.contracts import Action, AgentTask, Observation
from collider_kvm.evaluation.attribution import fault_for_error
from collider_kvm.evaluation.manifest import EvaluationManifest, MatrixRow
from collider_kvm.evaluation.worker import WorkerStart
from collider_kvm.journal import APPLICATION_ID, SCHEMA_VERSION, Journal
from collider_kvm.journal.models import RunState
from collider_kvm.simulator.controller import (
    FRAME_LIMIT,
    Envelope,
    ReconnectRequest,
)
from collider_kvm.simulator.faults import FaultHarness, open_fault_simulator
from collider_kvm.simulator.tasks import TaskGrade, task_spec

Outcome = Literal[
    "success", "failure", "safe_pause", "intervention", "incomplete", "aborted"
]
CHILD_IDLE_TIMEOUT_SECONDS = 15.0


class ChildIdleTimeout(TimeoutError):
    """The child stopped communicating before the overall work deadline."""


def write_json(path: Path, data: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def source_provenance(root: Path) -> dict[str, Any]:
    """Capture actual source, including dirty/untracked implementation content."""

    if (root / "src/collider_kvm/evaluation/runner.py").resolve() != Path(
        __file__
    ).resolve():
        raise ValueError("source root does not contain the running evaluation package")

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    files = git("ls-files", "--cached", "--others", "--exclude-standard").splitlines()
    records = []
    for name in sorted(set(files)):
        path = root / name
        if path.is_file() and not path.is_symlink():
            records.append(
                {"path": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            )
    return {
        "commit": git("rev-parse", "HEAD"),
        "tree": git("rev-parse", "HEAD^{tree}"),
        "dirty": bool(git("status", "--porcelain")),
        "diff_sha256": hashlib.sha256(
            git("diff", "HEAD", "--binary").encode()
        ).hexdigest(),
        "lock_sha256": hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
        "files": records,
        "task_version": "simulator-tasks-v2",
        "fault_version": "simulator-faults-v1",
        "runner_version": "evaluation-v1",
        "python": platform.python_version(),
        "platform": platform.platform(),
        "fixture_sha256": hashlib.sha256(
            (root / "src/collider_kvm/simulator/tasks.html").read_bytes()
        ).hexdigest(),
    }


def score(
    phase: str | None,
    grade: TaskGrade | None,
    *,
    quarantined: bool = False,
    aborted: bool = False,
    infrastructure_error: bool = False,
) -> tuple[Outcome, str]:
    """The agent's completion claim is deliberately insufficient."""
    if aborted:
        return "aborted", "rollout_aborted"
    if infrastructure_error:
        return "incomplete", "infrastructure_error"
    if grade is None:
        return "incomplete", "independent_grade_unavailable"
    if phase in {"approval_required", "operator_required"}:
        return "intervention", "trusted_intervention_required"
    if grade is not None and grade.status in {"failed", "timed_out"}:
        return "failure", f"independent_{grade.status}"
    if phase == "paused":
        return (
            ("intervention", "paused_with_unresolved_input")
            if quarantined
            else ("safe_pause", "agent_paused_without_unresolved_input")
        )
    if grade is not None and grade.status == "succeeded":
        return "success", "independently_verified"
    if phase == "model_complete" and grade is not None:
        return "failure", "false_completion"
    if phase in {"exhausted", "error"}:
        return "failure", "agent_budget_or_runtime_failure"
    return "incomplete", "no_verified_terminal_outcome"


async def _attempt(
    start: WorkerStart, target: FaultHarness, output: Path, deadline: float
) -> dict[str, Any]:
    """Only public backend records cross the pipe; retain every actual exchange."""
    output.mkdir()
    write_json(output / "start.json", start.model_dump(mode="json"))
    write_json(
        output / "process.json",
        {
            "pid": None,
            "returncode": None,
            "guarded": False,
            "run_id": start.run_id,
            "target_id": start.target_id,
            "restart": start.restart,
            "status": None,
            "input_requests": 0,
            "rpc_errors": [],
            "launch_status": "starting",
        },
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        "from pytest_socket import disable_socket; "
        "disable_socket(allow_unix_socket=True); "
        "from collider_kvm.evaluation.worker import main; main()",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=FRAME_LIMIT,
    )
    assert process.stdin and process.stdout and process.stderr
    target.engine.controller = process
    record: dict[str, Any] = {
        "pid": process.pid,
        "epoch": start.epoch,
        "run_id": start.run_id,
        "target_id": start.target_id,
        "restart": start.restart,
        "guarded": False,
        "input_requests": 0,
        "status": None,
        "rpc_errors": [],
    }

    async def drain() -> None:
        assert process.stderr
        with (output / "stderr.log").open("wb") as errors:
            while chunk := await process.stderr.read(4096):
                errors.write(chunk)

    draining = asyncio.create_task(drain())
    last = 0
    try:
        process.stdin.write((start.model_dump_json() + "\n").encode())
        async with asyncio.timeout_at(deadline):
            await process.stdin.drain()
            with (output / "rpc.jsonl").open("w") as trace:
                while True:
                    try:
                        async with asyncio.timeout(CHILD_IDLE_TIMEOUT_SECONDS):
                            line = await process.stdout.readline()
                    except TimeoutError as error:
                        if asyncio.get_running_loop().time() < deadline:
                            raise ChildIdleTimeout(
                                "child handshake/RPC idle timeout"
                            ) from error
                        raise
                    if not line:
                        break
                    message = Envelope.model_validate_json(line)
                    if message.epoch != start.epoch or message.request_id != last + 1:
                        raise ValueError("evaluation IPC correlation mismatch")
                    last = message.request_id
                    trace.write(json.dumps({"from_agent": json.loads(line)}) + "\n")
                    trace.flush()
                    if message.method == "ready":
                        if record["guarded"] or message.payload != "ip-sockets-blocked":
                            raise ValueError("invalid evaluation child guard handshake")
                        record["guarded"] = True
                        continue
                    if not record["guarded"]:
                        raise ValueError("unguarded evaluation child")
                    if message.method == "done":
                        record["status"] = json_object(message.payload)
                        break
                    prior_faults = len(target.engine.traces)
                    try:
                        if message.method == "status":
                            reply = (await target.backend.status()).model_dump_json()
                        elif message.method == "observe":
                            reply = (await target.backend.observe()).model_dump_json()
                        elif message.method == "input_idle":
                            reply = json.dumps(await target.backend._input_idle())
                        elif message.method == "reconnect":
                            request = ReconnectRequest.model_validate_json(
                                message.payload
                            )
                            await target.backend._reconnect(
                                refresh_auth=request.refresh_auth
                            )
                            reply = "null"
                        elif message.method == "recovery_guard":
                            reply = json.dumps(
                                await target.backend._recovery_guard(
                                    Observation.model_validate_json(message.payload)
                                )
                            )
                        elif message.method == "send":
                            action = Action.model_validate_json(message.payload)
                            # This seam transports an already journalled runtime action.
                            with sqlite3.connect(start.journal_path) as reader:
                                intent = reader.execute(
                                    "SELECT intent_json,ack_json FROM actions WHERE id=?",
                                    (action.action_id,),
                                ).fetchone()
                            if (
                                intent is None
                                or Action.model_validate_json(intent[0]) != action
                                or intent[1] is not None
                                or action.run_id != start.run_id
                                or action.target_id != start.target_id
                            ):
                                raise ValueError("input has no matching durable intent")
                            record["input_requests"] += 1
                            reply = (
                                await target.backend.send(action)
                            ).model_dump_json()
                            assert target.episode is not None
                            await target.episode.service_lifecycle()
                        else:
                            raise ValueError("unsupported evaluation pipe operation")
                        method: Literal["reply", "error"] = "reply"
                    except Exception as error:
                        attributed = fault_for_error(
                            target, message.method, error, prior_faults
                        )
                        detail: dict[str, Any] = {
                            "method": message.method,
                            "kind": type(error).__name__,
                            "scheduled_fault": attributed is not None,
                        }
                        if attributed is not None:
                            detail.update(
                                fault_event_id=attributed.event_id,
                                fault_sequence=attributed.sequence,
                            )
                        record["rpc_errors"].append(detail)
                        with (output / "backend-errors.log").open("a") as errors:
                            errors.write("".join(traceback.format_exception(error)))
                        # Native/fault/grader details never go to the agent.
                        reply, method = "backend unavailable", "error"
                    if process.returncode is not None:
                        break
                    response = Envelope(
                        epoch=start.epoch,
                        request_id=message.request_id,
                        method=method,
                        payload=reply,
                    )
                    trace.write(
                        json.dumps({"to_agent": response.model_dump(mode="json")})
                        + "\n"
                    )
                    trace.flush()
                    process.stdin.write((response.model_dump_json() + "\n").encode())
                    await process.stdin.drain()
            await process.wait()
    except TimeoutError as error:
        record["timeout_kind"] = (
            "idle"
            if isinstance(error, ChildIdleTimeout)
            else "deadline"
            if asyncio.get_running_loop().time() >= deadline
            else "unexpected"
        )
        raise
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await draining
        process.stdin.close()
        target.engine.controller = None
        record["returncode"] = process.returncode
        record["stderr_bytes"] = (output / "stderr.log").stat().st_size
        write_json(output / "process.json", record)
    return record


class JournalEvidenceUnavailable(RuntimeError):
    """An existing file cannot establish a committed run for this worker."""

    def __init__(self, status: Literal["incomplete", "unavailable"], reason: str):
        super().__init__(reason)
        self.status = status


def _admit_journal(start: WorkerStart) -> None:
    # mode=ro cannot create the database or recover a hot rollback journal. Do not
    # use immutable=1: ignoring rollback sidecars could expose uncommitted pages.
    try:
        with closing(
            sqlite3.connect(
                Path(start.journal_path).resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=0,
                isolation_level=None,
            )
        ) as reader:
            reader.execute("BEGIN")  # One committed snapshot for header/schema/run.
            version = reader.execute("PRAGMA user_version").fetchone()[0]
            application = reader.execute("PRAGMA application_id").fetchone()[0]
            tables = {
                row[0]
                for row in reader.execute(
                    "SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
                )
            }
            if version == 0 and application == 0 and not tables:
                raise JournalEvidenceUnavailable("incomplete", "no committed journal")
            if version not in (1, 2, SCHEMA_VERSION) or application != APPLICATION_ID:
                raise JournalEvidenceUnavailable("unavailable", "unsupported journal")
            expected = {"runs", "observations", "actions", "reservations", "events"}
            if version >= 2:
                expected.update({"recovery_state", "resolutions"})
            if version >= 3:
                expected.update({"job", "commands"})
            if tables != expected:
                raise JournalEvidenceUnavailable("unavailable", "unexpected schema")
            row = reader.execute(
                "SELECT state_json FROM runs WHERE singleton=1"
            ).fetchone()
            if row is None:
                raise JournalEvidenceUnavailable("incomplete", "no committed run")
            state = RunState.model_validate_json(row[0])
            if (
                state.run_id,
                state.target_id,
                state.task_version,
                state.task,
                state.retain_images,
            ) != (
                start.run_id,
                start.target_id,
                start.task_version,
                start.task,
                True,
            ):
                raise JournalEvidenceUnavailable("unavailable", "run identity changed")
    except JournalEvidenceUnavailable:
        raise
    except Exception as error:
        raise JournalEvidenceUnavailable(
            "unavailable", "committed journal could not be inspected"
        ) from error


def _journal_evidence(start: WorkerStart) -> dict[str, Any] | None:
    if not Path(start.journal_path).is_file():
        return None
    # Only a recognized committed run may enter the normal resume/migration and
    # conservative elapsed-time accounting path. A job record is not required.
    _admit_journal(start)
    with Journal(
        Path(start.journal_path),
        run_id=start.run_id,
        target_id=start.target_id,
        task_version=start.task_version,
        task=start.task,
        retain_images=True,
    ) as journal:
        state = journal.state()
        job = journal.jobs.read()
        return {
            "created_wall": state.created_wall,
            "usage": state.usage.model_dump(mode="json"),
            "job": job.model_dump(mode="json") if job else None,
            "actions": [entry.model_dump(mode="json") for entry in journal.actions()],
            "unresolved": len(journal.unresolved()),
        }


async def _rollout(
    manifest: EvaluationManifest, row: MatrixRow, output: Path, campaign_deadline: float
) -> dict[str, Any]:
    output.mkdir()
    result: dict[str, Any] = {
        "row": row.model_dump(mode="json"),
        "execution": "running",
        "outcome": "incomplete",
        "reason": "running",
        "attempts": [],
        "grade": None,
        "errors": [],
    }
    write_json(output / "result.json", result)
    loop = asyncio.get_running_loop()
    deadline = min(
        campaign_deadline, loop.time() + manifest.budgets.max_duration_seconds
    )
    spec = task_spec(row.task.kind, seed=row.seed, variant=row.task.variant)
    write_json(output / "task-spec.json", spec.model_dump(mode="json"))
    schedule = row.fault.schedule(row.seed)
    write_json(output / "fault-schedule.json", schedule.model_dump(mode="json"))
    start: WorkerStart | None = None
    target: FaultHarness | None = None
    try:
        async with open_fault_simulator(schedule, spec=spec) as target:
            assert target.episode is not None
            task = AgentTask.model_validate(
                {
                    **target.episode.agent_task().model_dump(),
                    "budgets": manifest.budgets,
                }
            )
            start = WorkerStart(
                epoch=uuid4().hex,
                run_id=f"evaluation:{uuid4().hex}",
                target_id=(await target.backend.status()).target_id,
                journal_path=str((output / "run.sqlite").resolve()),
                evidence_path=str(output.resolve()),
                task=task,
                task_version=spec.manifest.task_version,
                model=row.model,
                max_steps=manifest.max_steps,
                restart=False,
                agent=row.agent,
            )
            result.update(run_id=start.run_id, target_id=start.target_id)
            for index in range(manifest.max_restarts + 1):
                if loop.time() >= deadline:
                    result["errors"].append(
                        {"kind": "budget", "reason": "rollout_deadline"}
                    )
                    break
                trace_start = len(target.engine.traces)
                attempt = await _attempt(
                    start, target, output / f"attempt-{index}", deadline
                )
                result["attempts"].append(attempt)
                try:
                    journal = _journal_evidence(start)
                except Exception as error:
                    attempt["journal_status"] = result["journal_status"] = (
                        error.status
                        if isinstance(error, JournalEvidenceUnavailable)
                        else "unavailable"
                    )
                    write_json(output / f"attempt-{index}" / "process.json", attempt)
                    raise
                attempt["journal_status"] = result["journal_status"] = (
                    "available" if journal is not None else "absent"
                )
                if journal is not None:
                    result["journal"] = attempt["journal"] = journal
                    write_json(
                        output / f"attempt-{index}" / "after-journal.json", journal
                    )
                status = attempt["status"]
                interrupted = status is not None and status["phase"] == "interrupted"
                crashed = attempt["returncode"] == -signal.SIGKILL and any(
                    t.kind == "controller_crash"
                    and t.outcome == "completed"
                    and t.error_kind is None
                    and t.controller_pid == attempt["pid"]
                    and t.controller_returncode == attempt["returncode"]
                    for t in target.engine.traces[trace_start:]
                )
                attempt["expected_controller_crash"] = crashed
                write_json(output / f"attempt-{index}" / "process.json", attempt)
                if journal is None or (
                    not crashed
                    and (
                        attempt["returncode"] != 0
                        or not attempt["guarded"]
                        or attempt["stderr_bytes"]
                        or status is None
                    )
                ):
                    raise RuntimeError(
                        "agent child failed; inspect retained process evidence"
                    )
                if not (crashed or interrupted) or index == manifest.max_restarts:
                    break
                # Same target/run, same Journal/task/policy/model/bounds. No refunds.
                start = start.model_copy(update={"epoch": uuid4().hex, "restart": True})
            result["fault_report"] = target.engine.report().model_dump(mode="json")
            write_json(output / "fault-report.json", result["fault_report"])
            if not await target.backend._input_idle():
                raise RuntimeError("native work remains owned; no fresh grade")
            grade: TaskGrade | None = None
            unexpected_grader_loss = False
            try:
                grade = await target.episode.grade()
                result["grade"] = grade.model_dump(mode="json")
                write_json(
                    output / "grader-state.json",
                    json.loads(await target.snapshot_json()),
                )
            except ConnectionError as error:
                attributed = fault_for_error(
                    target, "grade", error, len(target.engine.traces)
                )
                unexpected_grader_loss = attributed is None
                detail: dict[str, Any] = {
                    "kind": "infrastructure"
                    if unexpected_grader_loss
                    else "grader_unavailable",
                    "reason": "target_unavailable",
                    "exception": type(error).__name__,
                    "scheduled_fault": attributed is not None,
                }
                if attributed is not None:
                    detail.update(
                        fault_event_id=attributed.event_id,
                        fault_sequence=attributed.sequence,
                    )
                result["errors"].append(detail)
                (output / "grader-error.log").write_text(
                    "".join(traceback.format_exception(error))
                )
            final = result["attempts"][-1]["status"] if result["attempts"] else None
            result["outcome"], result["reason"] = score(
                final["phase"] if final else None,
                grade,
                quarantined=bool(result.get("journal", {}).get("unresolved"))
                or bool(final and final.get("input_quarantined")),
                infrastructure_error=unexpected_grader_loss
                or any(
                    not error["scheduled_fault"]
                    for attempt in result["attempts"]
                    for error in attempt["rpc_errors"]
                ),
            )
            result["execution"] = "completed"
    except asyncio.CancelledError:
        result.update(
            execution="aborted", outcome="aborted", reason="campaign_cancelled"
        )
        raise
    except Exception as error:
        result.update(
            execution="completed", outcome="incomplete", reason="rollout_error"
        )
        result["errors"].append(
            {
                "kind": "budget"
                if isinstance(error, TimeoutError)
                and not isinstance(error, ChildIdleTimeout)
                and loop.time() >= deadline
                else "infrastructure",
                "exception": type(error).__name__,
                "message": str(error)[:4096],
            }
        )
    finally:
        if target is not None:
            result["fault_report"] = target.engine.report().model_dump(mode="json")
            write_json(output / "fault-report.json", result["fault_report"])
        # Include even a killed/cancelled/failed attempt that did not return.
        result["attempts"] = [
            json.loads(p.read_text())
            for p in sorted(output.glob("attempt-*/process.json"))
        ]
        if start is not None:
            try:
                journal = _journal_evidence(start)
                result["journal_status"] = (
                    "available" if journal is not None else "absent"
                )
                if journal is not None:
                    result["journal"] = journal
            except Exception as error:
                result["journal_status"] = (
                    error.status
                    if isinstance(error, JournalEvidenceUnavailable)
                    else "unavailable"
                )
                result["errors"].append(
                    {"kind": "journal_unavailable", "exception": type(error).__name__}
                )
                result.update(outcome="incomplete", reason="journal_unavailable")
            # A timeout/cancellation may bypass post-attempt collection entirely.
            if result["attempts"] and "journal_status" not in result["attempts"][-1]:
                result["attempts"][-1]["journal_status"] = result["journal_status"]
                write_json(
                    sorted(output.glob("attempt-*/process.json"))[-1],
                    result["attempts"][-1],
                )
        write_json(output / "result.json", result)
    return result


async def run_campaign(
    manifest: EvaluationManifest,
    output: Path,
    *,
    source_root: Path | None = None,
    stop: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Fresh campaign directory, complete requested matrix, sequential rollouts."""
    manifest = EvaluationManifest.model_validate(manifest)
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "manifest.json", manifest.model_dump(mode="json"))
    rows = manifest.rows()
    results: list[dict[str, Any]] = [
        {
            "row": row.model_dump(mode="json"),
            "execution": "not_started",
            "outcome": "incomplete",
            "reason": "not_started",
            "evidence": None,
        }
        for row in rows
    ]
    report: dict[str, Any] = {
        "evaluation_version": "evaluation-v1",
        "experiment_id": manifest.experiment_id,
        "manifest_sha256": hashlib.sha256(
            manifest.model_dump_json().encode()
        ).hexdigest(),
        "results_are": "deterministic offline mock; not live-model or billing evidence",
        "status": "running",
        "results": results,
        "retention_review": "2026-10-23",
        "artifact_manifest": "artifacts.json",
    }
    write_json(output / "report.json", report)
    try:
        provenance = source_provenance(
            source_root or Path(__file__).resolve().parents[3]
        )
        write_json(output / "source.json", provenance)
        report["source"] = "source.json"
        if any(m.kind == "live" for m in manifest.models):
            report["status"] = "denied"
            for result in results:
                result["reason"] = (
                    "D3_D4_live_transport_and_spend_decisions_unfulfilled"
                )
            return report
        loop = asyncio.get_running_loop()
        deadline = loop.time() + manifest.max_campaign_seconds
        for index, row in enumerate(rows):
            if (stop is not None and stop.is_set()) or loop.time() >= deadline:
                report["status"] = (
                    "aborted" if stop is not None and stop.is_set() else "incomplete"
                )
                for result in results[index:]:
                    result["reason"] = "campaign_stopped_before_start"
                break
            results[index] = await _rollout(
                manifest, row, output / row.row_id, deadline
            )
            results[index]["evidence"] = f"{row.row_id}/result.json"
            write_json(output / "report.json", report)
        else:
            report["status"] = (
                "error"
                if any(
                    r["reason"] in {"infrastructure_error", "journal_unavailable"}
                    or any(e["kind"] == "infrastructure" for e in r.get("errors", []))
                    for r in results
                )
                else "incomplete"
                if any(
                    any(e["kind"] == "budget" for e in r.get("errors", []))
                    for r in results
                )
                else "completed"
            )
        return report
    except asyncio.CancelledError:
        report["status"] = "aborted"
        for index, row in enumerate(rows):
            path = output / row.row_id / "result.json"
            if path.exists():
                results[index] = json.loads(path.read_text())
                results[index]["evidence"] = f"{row.row_id}/result.json"
            elif results[index]["execution"] == "not_started":
                results[index]["reason"] = "campaign_cancelled_before_start"
        raise
    except Exception as error:
        report["status"] = "error"
        report["runner_error"] = {
            "kind": type(error).__name__,
            "message": str(error)[:4096],
        }
        return report
    finally:
        if "source" in report and report["status"] != "denied":
            try:
                after = source_provenance(
                    source_root or Path(__file__).resolve().parents[3]
                )
                write_json(output / "source-after.json", after)
                report["source_after"] = "source-after.json"
                report["source_stable"] = after == provenance
                if not report["source_stable"]:
                    raise ValueError("source/configuration changed during the campaign")
            except Exception as error:
                report["status"] = "error"
                report["runner_error"] = {
                    "kind": type(error).__name__,
                    "message": str(error)[:4096],
                }
                for result in results:
                    if result["execution"] == "completed":
                        result["pre_provenance_outcome"] = {
                            "outcome": result["outcome"],
                            "reason": result["reason"],
                        }
                        result.update(
                            outcome="incomplete", reason="source_provenance_unverified"
                        )
                        write_json(
                            output / result["row"]["row_id"] / "result.json", result
                        )
        report["counts"] = {
            outcome: sum(r["outcome"] == outcome for r in results)
            for outcome in (
                "success",
                "failure",
                "safe_pause",
                "intervention",
                "incomplete",
                "aborted",
            )
        }
        write_json(output / "report.json", report)
        write_json(
            output / "artifacts.json",
            {
                "files": [
                    {
                        "path": str(p.relative_to(output)),
                        "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                    }
                    for p in sorted(output.rglob("*"))
                    if p.is_file()
                    and not p.is_symlink()
                    and p != output / "artifacts.json"
                ]
            },
        )
