"""Versioned task configuration and its deliberately smaller planner view."""

from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from collider_kvm.contracts.actions import ActionKind
from collider_kvm.contracts.base import ContractModel, NonEmptyStr


class TaskBudgets(ContractModel):
    """Declared run limits; cumulative accounting belongs to the executor."""

    max_actions: int = Field(gt=0)
    max_duration_seconds: float = Field(gt=0, allow_inf_nan=False)
    max_model_calls: int = Field(ge=0)
    max_model_tokens: int = Field(ge=0)
    max_cost_usd: float = Field(ge=0, allow_inf_nan=False)


class FaultConfiguration(ContractModel):
    """Select an opaque evaluator-owned profile without defining its scheduler.

    A profile reference identifies separately versioned fixture configuration.
    Its contents and the deterministic seed never cross the planner boundary.
    The private simulator fault scheduler resolves separately versioned profiles;
    its expanded schedules and traces never enter AgentTask.
    """

    mode: Literal["none", "profile"] = "none"
    profile_ref: NonEmptyStr | None = None
    seed: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def profile_matches_mode(self) -> Self:
        if (self.mode == "profile") != (self.profile_ref is not None):
            raise ValueError("profile mode requires a profile_ref; none forbids one")
        return self


class AgentTask(ContractModel):
    """Public task input, excluding fixture, oracle, and fault configuration."""

    task_id: NonEmptyStr
    goal: NonEmptyStr
    allowed_actions: tuple[ActionKind, ...]
    budgets: TaskBudgets

    @field_validator("allowed_actions")
    @classmethod
    def actions_are_unique(
        cls, value: tuple[ActionKind, ...]
    ) -> tuple[ActionKind, ...]:
        if len(value) != len(set(value)):
            raise ValueError("allowed_actions must not contain duplicates")
        return value


class TaskManifest(ContractModel):
    """Evaluator-owned task specification; pass only ``agent_task()`` to a model.

    References are identifiers, not executable commands or inline fixture data.
    Their resolution and run-limit enforcement are outside schema validation.
    An empty allowed-actions tuple explicitly permits no actions.
    """

    task_id: NonEmptyStr
    task_version: NonEmptyStr
    goal: NonEmptyStr
    setup_ref: NonEmptyStr
    reset_ref: NonEmptyStr
    success_oracle_ref: NonEmptyStr
    allowed_actions: tuple[ActionKind, ...]
    budgets: TaskBudgets
    faults: FaultConfiguration

    @field_validator("allowed_actions")
    @classmethod
    def actions_are_unique(
        cls, value: tuple[ActionKind, ...]
    ) -> tuple[ActionKind, ...]:
        if len(value) != len(set(value)):
            raise ValueError("allowed_actions must not contain duplicates")
        return value

    def agent_task(self) -> AgentTask:
        """Construct the sole public projection; do not serialize the manifest."""
        return AgentTask(
            task_id=self.task_id,
            goal=self.goal,
            allowed_actions=self.allowed_actions,
            budgets=self.budgets,
        )
