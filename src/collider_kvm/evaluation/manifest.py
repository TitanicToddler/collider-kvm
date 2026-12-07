"""Private, bounded offline experiment selection. Never send this to an agent."""

import hashlib
from itertools import product
from math import prod
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from collider_kvm.contracts import ActionProposal, TaskBudgets
from collider_kvm.contracts.base import ContractModel
from collider_kvm.simulator.faults import FaultEvent, FaultSchedule
from collider_kvm.simulator.tasks import TaskKind, TaskVariant

Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
Seed = Annotated[int, Field(ge=0, le=0xFFFFFFFF)]


class EvaluationRecord(ContractModel):
    evaluation_version: Literal["evaluation-v1"] = "evaluation-v1"


class TaskSelection(EvaluationRecord):
    kind: TaskKind
    variant: TaskVariant = "dev-classic"


class ModelConfig(EvaluationRecord):
    """Finite offline scripts, without arbitrary endpoints, parameters or secrets."""

    model_id: Slug
    kind: Literal["script", "complete", "pause", "visible-button", "live"]
    model_version: Literal["offline-config-v1"] = "offline-config-v1"
    actions: tuple[ActionProposal, ...] = Field(default=(), max_length=80)

    @model_validator(mode="after")
    def script_only(self) -> Self:
        if self.kind != "script" and self.actions:
            raise ValueError("only a script accepts actions")
        return self


class AgentConfig(EvaluationRecord):
    agent_id: Slug = "durable"
    strategy: Literal["durable-v1", "cold-v1"] = "durable-v1"


class FaultCase(EvaluationRecord):
    fault_id: Slug
    events: tuple[FaultEvent, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def valid_schedule(self) -> Self:
        self.schedule(0)
        return self

    def schedule(self, seed: int) -> FaultSchedule:
        return FaultSchedule(
            seed=seed,
            profile_ref=f"evaluation-v1/{self.fault_id}",
            events=self.events,
        )


class EvaluationManifest(EvaluationRecord):
    experiment_id: Slug
    tasks: tuple[TaskSelection, ...] = Field(min_length=1, max_length=8)
    seeds: tuple[Seed, ...] = Field(min_length=1, max_length=32)
    faults: tuple[FaultCase, ...] = Field(min_length=1, max_length=8)
    models: tuple[ModelConfig, ...] = Field(min_length=1, max_length=8)
    agents: tuple[AgentConfig, ...] = Field(
        default=(AgentConfig(),), min_length=1, max_length=4
    )
    # Required, common to every member of every pair; never reissued on restart.
    budgets: TaskBudgets
    max_steps: int = Field(ge=1, le=100)
    max_restarts: int = Field(ge=0, le=3)
    max_campaign_seconds: float = Field(gt=0, le=3600)

    @model_validator(mode="after")
    def bounded_distinct_matrix(self) -> Self:
        for values in (self.tasks, self.seeds, self.faults, self.models, self.agents):
            keys = [
                v.model_dump_json() if isinstance(v, ContractModel) else v
                for v in values
            ]
            if len(set(keys)) != len(keys):
                raise ValueError("duplicate matrix selection")
        for values, field in (
            (self.faults, "fault_id"),
            (self.models, "model_id"),
            (self.agents, "agent_id"),
        ):
            if len({getattr(v, field) for v in values}) != len(values):
                raise ValueError(f"duplicate {field}")
        if (
            prod(
                len(values)
                for values in (
                    self.tasks,
                    self.seeds,
                    self.faults,
                    self.models,
                    self.agents,
                )
            )
            > 256
        ):
            raise ValueError("matrix exceeds 256 rollouts")
        if self.budgets.max_duration_seconds > 180:
            raise ValueError("rollout duration exceeds the task catalog deadline")
        if self.budgets.max_actions > 80 or self.budgets.max_model_calls > 100:
            raise ValueError("offline evaluation work limit exceeded")
        if self.budgets.max_model_tokens > 12000:
            raise ValueError("offline evaluation token limit exceeded")
        return self

    def rows(self) -> tuple["MatrixRow", ...]:
        rows: list[MatrixRow] = []
        for task, seed, fault, model, agent in product(
            self.tasks, self.seeds, self.faults, self.models, self.agents
        ):
            pair = (
                f"{task.kind}:{task.variant}:{seed}:{fault.fault_id}:{model.model_id}"
            )
            rows.append(
                MatrixRow(
                    row_id=f"row-{len(rows):04d}",
                    pair_id=hashlib.sha256(pair.encode()).hexdigest(),
                    task=task,
                    seed=seed,
                    fault=fault,
                    model=model,
                    agent=agent,
                )
            )
        return tuple(rows)


class MatrixRow(EvaluationRecord):
    row_id: str
    pair_id: str
    task: TaskSelection
    seed: Seed
    fault: FaultCase
    model: ModelConfig
    agent: AgentConfig
