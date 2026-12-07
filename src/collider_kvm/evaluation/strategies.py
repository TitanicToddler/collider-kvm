"""Host-side model context selection; safety/accounting never forget state."""

import hashlib
import json
import os
from io import BytesIO
from pathlib import Path
from typing import Literal

from PIL import Image

from collider_kvm.agent.planning import (
    Decision,
    ProgressContext,
    ProviderReply,
    VisionProvider,
)
from collider_kvm.contracts import (
    ActionProposal,
    AgentTask,
    Observation,
    Point,
    PointerClick,
)
from collider_kvm.evaluation.manifest import AgentConfig


def cold_progress(progress: ProgressContext, initial_actions: int) -> ProgressContext:
    """Expose this process's history only, including its own uncertain actions."""
    if progress.actions_recorded < initial_actions:
        raise ValueError("host action history regressed")
    count = progress.actions_recorded - initial_actions
    return ProgressContext(
        actions_recorded=count,
        recent=progress.recent[-min(count, 4) :] if count else (),
    )


class ContextProvider:
    """Adapt context before invoking the model; retain private audit separately."""

    def __init__(
        self,
        provider: VisionProvider,
        agent: AgentConfig,
        initial_actions: int,
        audit: Path,
        epoch: str,
    ) -> None:
        self.provider, self.agent = provider, agent
        self.initial_actions, self.audit, self.epoch = initial_actions, audit, epoch
        self.bound, self.timeout_seconds = provider.bound, provider.timeout_seconds
        self.fingerprint = (
            provider.fingerprint
            if agent.strategy == "durable-v1"
            else "cold-context-v1:" + provider.fingerprint
        )

    async def request(
        self,
        *,
        task: AgentTask,
        observation: Observation,
        progress: ProgressContext,
        mode: Literal["plan", "recover"],
    ) -> ProviderReply:
        exposed = (
            cold_progress(progress, self.initial_actions)
            if self.agent.strategy == "cold-v1"
            else progress
        )
        with self.audit.open("a") as log:
            log.write(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "epoch": self.epoch,
                        "strategy": self.agent.strategy,
                        "mode": mode,
                        "initial_actions": self.initial_actions,
                        "host_actions": progress.actions_recorded,
                        "provider_progress": exposed.model_dump(mode="json"),
                        "model_fingerprint": self.provider.fingerprint,
                        "task_sha256": hashlib.sha256(
                            task.model_dump_json().encode()
                        ).hexdigest(),
                        "image_sha256": hashlib.sha256(
                            observation.image_png
                        ).hexdigest(),
                    }
                )
                + "\n"
            )
        return await self.provider.request(
            task=task, observation=observation, progress=exposed, mode=mode
        )


def visible_button(observation: Observation) -> Decision:
    """Limited offline pixel heuristic, with no task comprehension or grading.

    Click the bounding center of visible blue primary-button pixels; otherwise
    claim completion. It cannot select named options or verify success. Equal
    failures are retained controls, never evidence of improvement.
    """
    with Image.open(BytesIO(observation.image_png)) as png:
        image = png.convert("RGB")
    if image.size != (
        observation.geometry.preview.width,
        observation.geometry.preview.height,
    ):
        raise ValueError("policy requires the public preview geometry")
    # Visible development-console colors, not fixture state or a task/seed table.
    points = [
        (x, y)
        for y in range(1, image.height)
        for x in range(1, image.width)
        if image.getpixel((x, y)) in {(46, 95, 137), (36, 78, 115)}
    ]
    proposal = None
    if len(points) >= 24:
        x = (min(p[0] for p in points) + max(p[0] for p in points)) // 2
        y = (min(p[1] for p in points) + max(p[1] for p in points)) // 2
        proposal = ActionProposal(
            operation=PointerClick(point=Point(space="preview", x=x, y=y)), risk="low"
        )
    return Decision(
        kind="action" if proposal else "complete",
        proposal=proposal,
        reason="offline visible-primary-button heuristic; success unverified",
    )
