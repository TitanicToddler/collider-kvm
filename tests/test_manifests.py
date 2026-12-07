import math

import pytest
from pydantic import ValidationError

from collider_kvm.contracts.tasks import (
    AgentTask,
    FaultConfiguration,
    TaskBudgets,
    TaskManifest,
)


def budgets() -> TaskBudgets:
    return TaskBudgets(
        max_actions=20,
        max_duration_seconds=120.0,
        max_model_calls=10,
        max_model_tokens=4000,
        max_cost_usd=0.5,
    )


def manifest() -> TaskManifest:
    return TaskManifest(
        task_id="confirm-target",
        task_version="fixture-v1",
        goal="Confirm the target.",
        setup_ref="fixture-private:setup-v1",
        reset_ref="fixture-private:reset-v1",
        success_oracle_ref="grader-private:confirmed-v1",
        allowed_actions=("key_press", "release_all"),
        budgets=budgets(),
        faults=FaultConfiguration(
            mode="profile", profile_ref="fault-private:disconnect-v1", seed=41
        ),
    )


def test_manifest_roundtrips_as_versioned_json() -> None:
    original = manifest()
    restored = TaskManifest.model_validate_json(original.model_dump_json())
    assert restored == original
    assert restored.schema_version == "1.0"
    assert restored.budgets.schema_version == "1.0"
    assert restored.faults.schema_version == "1.0"


def test_agent_projection_excludes_all_evaluator_configuration() -> None:
    original = manifest()
    task = original.agent_task()
    assert task == AgentTask(
        task_id=original.task_id,
        goal=original.goal,
        allowed_actions=original.allowed_actions,
        budgets=original.budgets,
    )
    assert set(task.model_dump()) == {
        "schema_version",
        "task_id",
        "goal",
        "allowed_actions",
        "budgets",
    }
    public_json = task.model_dump_json()
    assert "private" not in public_json
    assert "fixture-v1" not in public_json
    assert "41" not in public_json
    assert AgentTask.model_validate_json(public_json) == task
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AgentTask.model_validate(original.model_dump())


@pytest.mark.parametrize(
    "field",
    ["task_id", "task_version", "goal", "setup_ref", "reset_ref", "success_oracle_ref"],
)
def test_manifest_rejects_empty_required_text(field: str) -> None:
    data = manifest().model_dump()
    data[field] = ""
    with pytest.raises(ValidationError):
        TaskManifest.model_validate(data)


def test_allowed_actions_are_known_unique_and_can_be_empty() -> None:
    data = manifest().model_dump()
    data["allowed_actions"] = ("key_press", "key_press")
    with pytest.raises(ValidationError, match="duplicates"):
        TaskManifest.model_validate(data)
    data["allowed_actions"] = ("shell",)
    with pytest.raises(ValidationError):
        TaskManifest.model_validate(data)
    data["allowed_actions"] = ()
    assert TaskManifest.model_validate(data).agent_task().allowed_actions == ()
    agent_data = manifest().agent_task().model_dump()
    agent_data["allowed_actions"] = ("power", "power")
    with pytest.raises(ValidationError, match="duplicates"):
        AgentTask.model_validate(agent_data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_actions", 0),
        ("max_actions", True),
        ("max_duration_seconds", 0.0),
        ("max_duration_seconds", math.inf),
        ("max_duration_seconds", math.nan),
        ("max_model_calls", -1),
        ("max_model_calls", "10"),
        ("max_model_tokens", -1),
        ("max_cost_usd", -0.01),
        ("max_cost_usd", math.inf),
        ("max_cost_usd", math.nan),
    ],
)
def test_budget_limits_are_strict_finite_and_nonnegative(
    field: str, value: object
) -> None:
    data = budgets().model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        TaskBudgets.model_validate(data)


def test_zero_model_budgets_allow_explicit_offline_tasks() -> None:
    assert (
        TaskBudgets(
            max_actions=1,
            max_duration_seconds=1.0,
            max_model_calls=0,
            max_model_tokens=0,
            max_cost_usd=0.0,
        ).max_model_calls
        == 0
    )


def test_fault_configuration_requires_an_explicit_consistent_profile() -> None:
    assert FaultConfiguration().mode == "none"
    with pytest.raises(ValidationError, match="profile mode requires"):
        FaultConfiguration(mode="profile")
    with pytest.raises(ValidationError, match="none forbids"):
        FaultConfiguration(profile_ref="faults:v1")
    with pytest.raises(ValidationError):
        FaultConfiguration(mode="profile", profile_ref="")
    with pytest.raises(ValidationError):
        FaultConfiguration(mode="profile", profile_ref="faults:v1", seed=-1)


@pytest.mark.parametrize("nested_field", [None, "budgets", "faults"])
def test_manifest_rejects_unsupported_schema_versions(nested_field: str | None) -> None:
    data = manifest().model_dump()
    if nested_field is None:
        data["schema_version"] = "2.0"
    else:
        data[nested_field]["schema_version"] = "2.0"
    with pytest.raises(ValidationError):
        TaskManifest.model_validate(data)


def test_unknown_configuration_fields_are_rejected() -> None:
    data = manifest().model_dump()
    data["oracle_answer"] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        TaskManifest.model_validate(data)
