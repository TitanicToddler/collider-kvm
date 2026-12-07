"""Descriptive metrics from archived JSON only; no journal/runtime authority."""

import json
import math
from collections import Counter
from datetime import datetime
from statistics import median
from typing import Any

from collider_kvm.evaluation.report_privacy import (
    EvidenceTree,
    ReportError,
    strict_json,
)

OUTCOMES = ("success", "failure", "safe_pause", "intervention", "incomplete", "aborted")
RESOURCE_UNITS = {
    "steps": "cumulative host job steps",
    "actions": "cumulative intent/action charges",
    "model_calls": "accounted/reserved mock calls, not billing",
    "model_tokens": "accounted/reserved synthetic tokens, not observed provider tokens",
    "cost_microusd": "accounted fake micro-USD units, not billed currency",
    "elapsed_seconds": "conservative source wall seconds, including downtime; not monotonic",
}


def obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def nonnegative(value: Any) -> int | float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return int(value) if type(value) is int else float(value)


def timing(tree: EvidenceTree, row_id: str, attempts: list[Any]) -> dict[str, Any]:
    spans: list[float] = []
    sends = invalid = files = 0
    for index in range(len(attempts)):
        try:
            data = tree.bytes(f"{row_id}/attempt-{index}/rpc.jsonl")
        except (OSError, ReportError):
            continue
        files += 1
        pending: dict[tuple[Any, Any], dict[str, Any]] = {}
        views: dict[str, str] = {}
        try:
            for line in data.splitlines():
                record = obj(strict_json(line))
                if "from_agent" in record:
                    message = obj(record["from_agent"])
                    pending[(message.get("epoch"), message.get("request_id"))] = message
                    if message.get("method") == "send":
                        sends += 1
                    continue
                message = obj(record.get("to_agent"))
                request = pending.pop(
                    (message.get("epoch"), message.get("request_id")), {}
                )
                if message.get("method") != "reply":
                    continue
                payload = obj(strict_json(message.get("payload", "{}")))
                if request.get("method") == "observe":
                    if isinstance(payload.get("observation_id"), str) and isinstance(
                        payload.get("received_at"), str
                    ):
                        views[payload["observation_id"]] = payload["received_at"]
                elif request.get("method") == "send":
                    action = obj(strict_json(request.get("payload", "{}")))
                    if payload.get("action_id") != action.get("action_id"):
                        invalid += 1
                        continue
                    before = views.get(action.get("observation_id", ""))
                    after = payload.get("acknowledged_at")
                    if before and isinstance(after, str):
                        left, right = (
                            datetime.fromisoformat(before),
                            datetime.fromisoformat(after),
                        )
                        if left.tzinfo is None or right.tzinfo is None:
                            invalid += 1
                            continue
                        span = (right - left).total_seconds()
                        if span < 0:
                            invalid += 1
                        else:
                            spans.append(span)
        except (ValueError, TypeError, KeyError):
            invalid += 1
    return {
        "evidence_available": files == len(attempts) and bool(attempts),
        "rpc_files_read": files,
        "send_requests_recorded": sends,
        "sample_count": len(spans),
        "samples_seconds": spans,
        "median_seconds": median(spans) if spans else None,
        "unavailable_or_invalid_spans": max(0, sends - len(spans)),
        "invalid_clock_or_correlation_records": invalid,
        "domain": "source host-wall timestamp span: observation receipt to ACK timestamp",
        "limitation": "Includes inference/preparation/dispatch; not transport-only latency or a monotonic measurement. Missing ACKs/timestamps are unavailable, not zero.",
    }


def row_metrics(tree: EvidenceTree, row_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    attempts = raw.get("attempts", [])
    if not isinstance(attempts, list):
        raise ReportError("invalid attempt records")
    journal = obj(raw.get("journal"))
    usage = obj(journal.get("usage"))
    job = obj(journal.get("job"))
    latest = obj(obj(attempts[-1]).get("status")) if attempts else {}
    steps = job.get("steps")
    resources = {
        key: nonnegative(usage.get(key)) for key in RESOURCE_UNITS if key != "steps"
    }
    resources["steps"] = (
        len(steps) if isinstance(steps, list) else nonnegative(latest.get("steps"))
    )
    recorded_actions = journal.get("actions")
    actions = recorded_actions
    actions = actions if isinstance(actions, list) else []
    operations = Counter(
        json.dumps(obj(obj(e).get("action")).get("operation"), sort_keys=True)
        for e in actions
    )
    faults = obj(raw.get("fault_report"))
    traces = faults.get("traces")
    delivered = (
        sum(
            obj(t).get("outcome") == "completed" and obj(t).get("error_kind") is None
            for t in traces
        )
        if isinstance(traces, list)
        else None
    )
    pids = [obj(a).get("pid") for a in attempts]
    real_pids = [p for p in pids if type(p) is int and p > 0]
    relaunched = (
        len(set(real_pids)) - 1 if real_pids and len(real_pids) == len(pids) else None
    )
    assessments = None
    for name in ("context-audit.jsonl", "provider-requests.jsonl"):
        try:
            records = [
                obj(strict_json(line))
                for line in tree.bytes(f"{row_id}/{name}").splitlines()
            ]
            assessments = sum(r.get("mode") == "recover" for r in records)
            break
        except (OSError, ValueError):
            continue
    outcome = raw.get("outcome")
    if delivered is None:
        recovery = "fault evidence unavailable"
    elif delivered == 0:
        recovery = "no delivered fault; pending events are not recovery"
    elif relaunched:
        recovery = (
            f"{outcome} after delivered fault and actual relaunch (association only)"
        )
    else:
        recovery = (
            "delivered fault without proven relaunch; no recovery-success inference"
        )
    return {
        "resources": resources,
        "resource_units": RESOURCE_UNITS,
        "resource_provenance": "Archived row-level journal collection (steps may use final worker status). Missing row accounting stays unavailable; earlier per-attempt snapshots are neither selected as fallback nor summed.",
        "actual_observed_provider_tokens": None,
        "actual_billed_cost": None,
        "accounting_snapshots": [
            {
                "attempt": index,
                "pid": obj(attempt).get("pid"),
                "phase": obj(obj(attempt).get("status")).get("phase"),
                "created_wall": obj(obj(attempt).get("journal")).get("created_wall"),
                "usage": obj(obj(obj(attempt).get("journal")).get("usage")),
            }
            for index, attempt in enumerate(attempts)
        ],
        "snapshot_note": "Per-attempt archived charges are preserved separately; final collection may tick elapsed again. No snapshots are summed or adjusted.",
        "timing": timing(tree, row_id, attempts),
        "recovery": {
            "planned_events": nonnegative(faults.get("planned")),
            "delivered_events": delivered,
            "pending_events": faults.get("pending"),
            "actual_relaunches": relaunched,
            "recorded_assessment_requests": assessments,
            "completed_assessments": None,
            "final_worker_phase": latest.get("phase"),
            "description": recovery,
            "unresolved_input": nonnegative(journal.get("unresolved")),
            "limitation": "Offline restarted workers demonstrate recovery/intervention, not new live planning continuation. Request logs/spies do not establish performance.",
        },
        "consequential_repeats": {
            "confirmed": None,
            "status": "unavailable",
            "reason": "Source snapshot has no host-verified consequential-effect/repeat record. Matching operations or ACKs are insufficient.",
            "repeated_operation_intents": sum(
                max(0, count - 1) for count in operations.values()
            )
            if isinstance(recorded_actions, list)
            else None,
        },
        "actual_human_approvals": None,
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    raw = [obj(r.get("raw")) for r in rows]
    started = sum(
        bool(r) and r.get("execution") not in (None, "not_started") for r in raw
    )
    graded = sum(
        obj(r.get("grade")).get("status")
        in {"in_progress", "succeeded", "failed", "timed_out"}
        for r in raw
    )
    successes = sum(
        r.get("outcome") == "success"
        and obj(r.get("grade")).get("status") == "succeeded"
        for r in raw
    )
    outcomes = Counter(r.get("outcome") for r in raw if r)
    resources = {}
    for name, unit in RESOURCE_UNITS.items():
        values = [obj(obj(r.get("metrics")).get("resources")).get(name) for r in rows]
        available = [
            number for value in values if (number := nonnegative(value)) is not None
        ]
        resources[name] = {
            "observed_accounted_sum": sum(available) if available else None,
            "maximum": max(available) if available else None,
            "available_rows": len(available),
            "unavailable_rows": len(rows) - len(available),
            "unit": unit,
        }
    recoveries = [obj(obj(row.get("metrics")).get("recovery")) for row in rows]
    spans = [
        float(span)
        for row in rows
        for span in obj(obj(row.get("metrics")).get("timing")).get(
            "samples_seconds", []
        )
    ]
    assessment_values = [
        number
        for r in recoveries
        if (number := nonnegative(r.get("recorded_assessment_requests"))) is not None
    ]
    return {
        "requested": len(rows),
        "result_records": sum(bool(r) for r in raw),
        "started": started,
        "independently_graded": graded,
        "missing_execution": len(rows) - started,
        "unavailable_grades": len(rows) - graded,
        "raw_outcome_counts": [
            {"outcome": key, "count": outcomes.get(key, 0)} for key in OUTCOMES
        ],
        "unrecognized_outcomes": [
            {"outcome": key, "count": value}
            for key, value in outcomes.items()
            if key not in OUTCOMES
        ],
        "verified_successes": successes if started else None,
        "source_success_outcomes": outcomes.get("success", 0) if started else None,
        "verified_fraction_of_requested": successes / len(rows)
        if started and rows
        else None,
        "verified_fraction_of_graded": successes / graded if graded else None,
        "intervention_outcomes": outcomes.get("intervention", 0),
        "uncertainty": "Descriptive archived mock counts only. Missing/ungraded slots remain explicit. Fixed deterministic controls/shared seeds/repeated writer or CI runs are not independent live samples; no inferential confidence interval, generalization or improvement estimate.",
        "resources": resources,
        "recovery": {
            "rows_with_delivered_fault": sum(
                bool(r.get("delivered_events")) for r in recoveries
            ),
            "fault_evidence_unavailable_rows": sum(
                r.get("delivered_events") is None for r in recoveries
            ),
            "rows_with_proven_relaunch": sum(
                bool(r.get("actual_relaunches")) for r in recoveries
            ),
            "relaunch_evidence_unavailable_rows": sum(
                r.get("actual_relaunches") is None for r in recoveries
            ),
            "recorded_assessment_requests": sum(assessment_values)
            if assessment_values
            else None,
            "completed_assessments": None,
            "causal_recovery_success_estimate": None,
        },
        "latency": {
            "timestamp_span_samples": len(spans),
            "median_seconds": median(spans) if spans else None,
            "minimum_seconds": min(spans) if spans else None,
            "maximum_seconds": max(spans) if spans else None,
            "meaning": "Descriptive observation-to-ACK host-wall spans including inference and dispatch. Not transport-only or monotonic latency.",
        },
        "confirmed_consequential_repeats": None,
        "actual_human_approvals": None,
        "billed_cost": None,
    }
