"""Private fixture configuration shared by journal/crash tests."""

from pathlib import Path
from typing import Any

from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import Action, AgentTask, KeyPress, Observation, TaskBudgets
from collider_kvm.journal import Journal

_targets: dict[Path, MockTarget] = {}


def journal_task(**limits: Any) -> AgentTask:
    return AgentTask(
        task_id="journal-fixture",
        goal="Confirm the visible target",
        allowed_actions=("key_press",),
        budgets=TaskBudgets.model_validate(
            {
                "max_actions": 3,
                "max_duration_seconds": 100.0,
                "max_model_calls": 3,
                "max_model_tokens": 100,
                "max_cost_usd": 0.001,
                **limits,
            }
        ),
    )


def open_journal(path: Path, **overrides: Any) -> Journal:
    identity = path.parent.resolve()
    if identity not in _targets:
        target = MockTarget()
        MockBackend(target)  # Allocate a real fresh mock incarnation, not an override.
        _targets[identity] = target
    arguments = {
        "run_id": f"run:{path.parent}",
        "target_id": _targets[identity].target_id,
        "task_version": "1",
        "task": journal_task(),
        "clock": lambda: 100.0,
        **overrides,
    }
    return Journal(path, **arguments)


def action_for(run: Journal, frame: Observation, action_id: str = "action") -> Action:
    return Action(
        run_id=run.state().run_id,
        action_id=action_id,
        target_id=frame.target_id,
        observation_id=frame.observation_id,
        connection_generation=frame.connection_generation,
        operation=KeyPress(key="ENTER"),
        risk="low",
    )
