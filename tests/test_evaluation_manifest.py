import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from collider_kvm.evaluation.manifest import EvaluationManifest
from collider_kvm.evaluation.runner import score
from collider_kvm.simulator.tasks import TaskGrade


def example(**changes: Any) -> EvaluationManifest:
    data = json.loads(Path("examples/offline-evaluation.json").read_text())
    data.update(changes)
    return EvaluationManifest.model_validate_json(json.dumps(data))


def test_matrix_is_exact_deterministic_and_pairs_share_all_limits() -> None:
    manifest = example(
        seeds=[0, 7],
        agents=[{"agent_id": "a"}, {"agent_id": "b"}],
    )
    rows = manifest.rows()
    assert len(rows) == 24 and rows == manifest.rows()
    assert len({row.row_id for row in rows}) == 24
    for left, right in zip(rows[::2], rows[1::2], strict=True):
        assert left.pair_id == right.pair_id
        assert left.model == right.model and left.seed == right.seed
        assert left.task == right.task and left.fault == right.fault
    assert manifest.max_restarts == 1
    assert (
        EvaluationManifest.model_validate_json(manifest.model_dump_json()) == manifest
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"seeds": [True]},
        {"seeds": [-1]},
        {"seeds": [2**32]},
        {"seeds": [1, 1]},
        {"tasks": []},
        {"tasks": [{"kind": "unknown"}]},
        {"tasks": [{"kind": "setup-wizard", "variant": "unknown"}]},
        {"models": [{"model_id": "has space", "kind": "complete"}]},
        {"models": [{"model_id": "x", "kind": "complete", "api_key": "forbidden"}]},
        {
            "models": [
                {"model_id": "x", "kind": "complete"},
                {"model_id": "x", "kind": "pause"},
            ]
        },
        {"max_restarts": 4},
        {"max_restarts": True},
        {"max_steps": 0},
        {"max_campaign_seconds": 0},
        {"evaluation_version": "evaluation-v2"},
        {"paid_cap": 1},
        {"budgets": {"max_actions": 1}},
        {
            "faults": [
                {
                    "fault_id": "bad",
                    "events": [
                        {
                            "event_id": "x",
                            "kind": "stale_frame",
                            "phase": "before_apply",
                            "occurrence": 1,
                        }
                    ],
                }
            ]
        },
    ],
)
def test_manifest_rejects_invalid_or_unbounded_selections(
    changes: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        example(**changes)


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_duration_seconds", 181.0),
        ("max_model_calls", 101),
        ("max_actions", 81),
        ("max_model_tokens", 12001),
        ("max_duration_seconds", float("inf")),
    ],
)
def test_common_budget_validation(field: str, value: object) -> None:
    budgets = example().budgets.model_dump(mode="json")
    budgets[field] = value
    with pytest.raises(ValidationError):
        example(budgets=budgets)


def test_duplicate_fault_triggers_and_oversized_matrix_rejected() -> None:
    fault = example().faults[1].model_dump(mode="json")
    fault["events"] *= 2
    with pytest.raises(ValidationError):
        example(faults=[fault])
    with pytest.raises(ValidationError, match="256"):
        example(seeds=list(range(32)), agents=[{"agent_id": "a"}, {"agent_id": "b"}])


@pytest.mark.parametrize(
    "phase,grade,flags,expected",
    [
        ("model_complete", "succeeded", {}, "success"),
        ("model_complete", "in_progress", {}, "failure"),
        ("model_complete", "failed", {}, "failure"),
        ("exhausted", "in_progress", {}, "failure"),
        ("error", "in_progress", {}, "failure"),
        ("paused", "in_progress", {}, "safe_pause"),
        ("paused", "failed", {}, "failure"),
        ("paused", "in_progress", {"quarantined": True}, "intervention"),
        ("operator_required", "in_progress", {}, "intervention"),
        ("approval_required", "succeeded", {}, "intervention"),
        ("interrupted", None, {}, "incomplete"),
        ("model_complete", None, {}, "incomplete"),
        ("model_complete", "succeeded", {"aborted": True}, "aborted"),
        ("model_complete", "succeeded", {"infrastructure_error": True}, "incomplete"),
    ],
)
def test_outcomes_do_not_conflate_claim_grade_pause_abort_or_infrastructure(
    phase: str, grade: Any, flags: dict[str, bool], expected: str
) -> None:
    verdict = TaskGrade(status=grade, reason="private test oracle") if grade else None
    assert score(phase, verdict, **flags)[0] == expected
