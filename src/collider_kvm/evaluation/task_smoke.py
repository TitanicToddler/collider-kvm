"""Scripted fixture path checks; these are not model/generalization results."""

import asyncio
import json
from dataclasses import asdict, dataclass
from io import BytesIO

from PIL import Image

from collider_kvm.contracts import Action, Observation, Point, PointerClick
from collider_kvm.simulator.tasks import (
    TASK_KINDS,
    TASK_VARIANTS,
    TaskEpisode,
    open_task,
    task_spec,
)


def _check_frame(observation: Observation) -> None:
    with Image.open(BytesIO(observation.image_png)) as image:
        image.load()
        if image.size != (
            observation.geometry.preview.width,
            observation.geometry.preview.height,
        ):
            raise RuntimeError("task preview dimensions do not match its PNG")
    if observation.capture.liveness != "verified":
        raise RuntimeError("task smoke requires verified synthetic render evidence")


async def _click(episode: TaskEpisode, selector: str, index: int) -> None:
    # Evaluator-only scripted routing. Selectors/configuration never go to a
    # model; actual target interaction still uses the public image/HID backend.
    before = await episode.backend.observe()
    _check_frame(before)
    box = await episode._session.page.locator(selector).bounding_box()
    if box is None:
        raise RuntimeError(f"scripted task control is unavailable: {selector}")
    point = Point(
        space="preview",
        x=int(
            (box["x"] + box["width"] / 2)
            * before.geometry.preview.width
            / before.geometry.native.width
        ),
        y=int(
            (box["y"] + box["height"] / 2)
            * before.geometry.preview.height
            / before.geometry.native.height
        ),
    )
    reply = await episode.backend.send(
        Action(
            run_id="scripted-task-smoke",
            action_id=f"input-{index}",
            target_id=before.target_id,
            observation_id=before.observation_id,
            connection_generation=before.connection_generation,
            operation=PointerClick(point=point),
            risk="low",
        )
    )
    if reply.status != "accepted" or reply.application != "unknown":
        raise RuntimeError("task smoke HID was not accepted")
    await episode.service_lifecycle()


@dataclass(frozen=True)
class TaskPathResult:
    task: str
    variant: str
    status: str


@dataclass(frozen=True)
class TaskSmokeResult:
    success: bool
    paths: tuple[TaskPathResult, ...]
    backend: str = "simulator"
    policy: str = "scripted-hid"
    model: str = "none"


async def run_task_smoke() -> TaskSmokeResult:
    """Exercise all task/variant paths without any live or mock vision model."""
    results: list[TaskPathResult] = []
    for variant in TASK_VARIANTS:
        for kind in TASK_KINDS:
            spec = task_spec(kind, seed=7, variant=variant)
            async with open_task(spec) as episode:
                if kind == "persist-setting":
                    controls = []
                    state = await episode.snapshot_state()
                    if state.draft_enabled != spec.fixture.target_enabled:
                        controls.append("#setting-toggle")
                    controls.extend(("#setting-save", "#setting-reboot"))
                elif kind == "setup-wizard":
                    controls = [
                        f"#profile-{spec.fixture.target_profile}",
                        "#wizard-next",
                        "#wizard-consent",
                        "#wizard-next",
                        "#wizard-finish",
                    ]
                elif kind == "boot-entry":
                    controls = [f"#boot-{spec.fixture.target_boot}", "#boot-launch"]
                else:
                    controls = [
                        f"#install-{spec.fixture.target_disk}",
                        "#install-next",
                        "#install-confirm",
                        "#install-write",
                        "#install-reboot",
                    ]
                for index, selector in enumerate(controls):
                    await _click(episode, selector, index)
                _check_frame(await episode.backend.observe())
                grade = await episode.grade()
                results.append(TaskPathResult(kind, variant, grade.status))
    return TaskSmokeResult(
        success=all(result.status == "succeeded" for result in results),
        paths=tuple(results),
    )


def main() -> int:
    result = asyncio.run(run_task_smoke())
    print(json.dumps(asdict(result), sort_keys=True))
    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
