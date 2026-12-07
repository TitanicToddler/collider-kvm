"""Deterministic OFFLINE FAKE policies for the recovery demonstration.

Templates are obtained solely from public PNGs and HID on a separate calibration
fixture. No DOM, oracle, journal, transport or authorization enters these objects.
This exact-image fixture comparator is not a live model or general vision system.
"""

import hashlib
from io import BytesIO
from typing import Literal

from PIL import Image

from collider_kvm.agent.recovery import RecoveryAssessment
from collider_kvm.contracts import (
    Action,
    ActionProposal,
    AgentTask,
    Observation,
    Point,
    PointerMove,
    TaskBudgets,
)
from collider_kvm.simulator import open_simulator


def pointer_task() -> AgentTask:
    return AgentTask(
        task_id="recovery-pointer",
        goal="Move the pointer over the left setting button without clicking; verify its visible hover highlight.",
        allowed_actions=("pointer_move",),
        budgets=TaskBudgets(
            max_actions=5,
            max_duration_seconds=90.0,
            max_model_calls=12,
            max_model_tokens=1000,
            max_cost_usd=0.001,
        ),
    )


class PointerModel:
    async def propose(
        self, *, task: AgentTask, observation: Observation
    ) -> ActionProposal:
        return ActionProposal(
            operation=PointerMove(
                point=Point(
                    space="preview",
                    x=observation.geometry.preview.width // 4,
                    y=observation.geometry.preview.height * 7 // 10,
                )
            ),
            risk="low",
        )


class ImageTemplateAssessor:
    def __init__(self, initial_png: bytes, completed_png: bytes) -> None:
        self._initial = self._feature(initial_png)
        self._completed = self._feature(completed_png)
        if self._initial == self._completed:
            raise ValueError("calibration images did not show a visible effect")

    @staticmethod
    def _feature(png: bytes) -> bytes:
        with Image.open(BytesIO(png)) as image:
            image.load()
            # The public simulator documentation identifies the liveness marker
            # at the top-left. Exclude it from visual progress, not freshness.
            body = image.convert("RGB").crop((8, 8, image.width, image.height))
            return repr(body.size).encode() + body.tobytes()

    async def assess(
        self, *, task: AgentTask, observation: Observation
    ) -> RecoveryAssessment:
        feature = self._feature(observation.image_png)
        status: Literal["satisfied", "not_satisfied", "unknown"] = (
            "satisfied"
            if feature == self._completed
            else "not_satisfied"
            if feature == self._initial
            else "unknown"
        )
        return RecoveryAssessment(
            postcondition=status,
            progress_key=hashlib.sha256(feature).hexdigest(),
            reason="offline fake policy compared public fixture pixels with public HID calibration examples",
        )


async def calibrate() -> tuple[bytes, bytes]:
    async with open_simulator(seed=0) as calibration:
        initial = await calibration.backend.observe()
        proposal = await PointerModel().propose(
            task=pointer_task(), observation=initial
        )
        action = Action(
            run_id="public-image-calibration",
            action_id="pointer",
            target_id=initial.target_id,
            observation_id=initial.observation_id,
            connection_generation=initial.connection_generation,
            **proposal.model_dump(exclude={"schema_version"}),
        )
        assert (await calibration.backend.send(action)).status == "accepted"
        completed = await calibration.backend.observe()
        ImageTemplateAssessor(initial.image_png, completed.image_png)
        return initial.image_png, completed.image_png
