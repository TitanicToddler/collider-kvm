"""Fair context ablation through actual workers, with host safety retained."""

import asyncio
import json
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from collider_kvm.agent.planning import ProgressContext, PublicStep
from collider_kvm.backends.mock import MockBackend, MockTarget
from collider_kvm.contracts import CoordinateTransform, Dimensions, KeyPress
from collider_kvm.evaluation import paired, runner
from collider_kvm.evaluation.strategies import cold_progress, visible_button
from tests.test_evaluation_regressions import config, fault
from tests.test_evaluation_runner import verify_artifacts

AGENTS = [
    {"agent_id": "cold", "strategy": "cold-v1"},
    {"agent_id": "durable", "strategy": "durable-v1"},
]


@pytest.mark.parametrize("color", [(46, 95, 137), (36, 78, 115), (255, 0, 0), None])
def test_pixel_policy_reacts_only_to_public_image(
    color: tuple[int, int, int] | None,
) -> None:
    frame = asyncio.run(MockBackend(MockTarget()).observe())
    size = Dimensions(width=32, height=32)
    frame = frame.model_copy(
        update={"geometry": CoordinateTransform(native=size, preview=size)}
    )
    geometry = frame.geometry.preview
    image = Image.new("RGB", (geometry.width, geometry.height), "white")
    if color is not None:
        ImageDraw.Draw(image).rectangle((10, 10, 20, 20), fill=color)
    stream = BytesIO()
    image.save(stream, format="PNG")
    decision = visible_button(frame.model_copy(update={"image_png": stream.getvalue()}))
    assert decision.kind == (
        "action" if color in {(46, 95, 137), (36, 78, 115)} else "complete"
    )
    if decision.proposal is not None:
        assert decision.proposal.operation.kind == "pointer_click"
        assert (
            decision.proposal.operation.point.x
            == decision.proposal.operation.point.y
            == 15
        )


def test_frozen_pairs_bind_full_shared_config() -> None:
    manifest = paired.offline_control()
    assert (
        paired.PairedManifest.model_validate_json(
            Path("examples/offline-paired-evaluation.json").read_bytes()
        )
        == manifest
    )
    rows = manifest.rows()
    assert rows == manifest.rows() and len(rows) == 40
    assert len({r.pair_id for r in rows}) == 20
    for left, right in zip(rows[::2], rows[1::2], strict=True):
        assert left.pair_id == right.pair_id
        assert left.model_dump(exclude={"agent", "row_id"}) == right.model_dump(
            exclude={"agent", "row_id"}
        )
        assert {left.agent.strategy, right.agent.strategy} == {"cold-v1", "durable-v1"}
    assert all(
        paired.pair_design_id(manifest, left) == paired.pair_design_id(manifest, right)
        for left, right in zip(rows[::2], rows[1::2], strict=True)
    )
    changed = manifest.model_copy(update={"max_steps": 3})
    assert paired.pair_design_id(changed, rows[0]) != paired.pair_design_id(
        manifest, rows[0]
    )


@pytest.mark.parametrize(
    "change",
    [
        {"seeds": [7, 8, 9, 10, 11]},
        {"agents": [{"agent_id": "durable"}]},
        {
            "models": [
                {"model_id": "a", "kind": "complete"},
                {"model_id": "b", "kind": "pause"},
            ]
        },
        {"max_restarts": 0},
        {"tasks": [{"kind": "setup-wizard"}]},
        {"faults": [{"fault_id": "clean"}]},
        {"paired_version": "paired-v2"},
        {"recovery_permission": True},
    ],
)
def test_paired_manifest_rejects_unfair_or_unreviewed_design(
    change: dict[str, Any],
) -> None:
    data = paired.offline_control().model_dump(mode="json")
    data.update(change)
    with pytest.raises(ValidationError):
        paired.PairedManifest.model_validate_json(json.dumps(data))


def test_cold_context_loses_only_old_agent_progress() -> None:
    old = PublicStep(operation=KeyPress(key="ENTER"), acknowledgement="missing")
    current = PublicStep(operation=KeyPress(key="TAB"), acknowledgement="uncertain")
    progress = ProgressContext(actions_recorded=5, recent=(old, current))
    assert cold_progress(progress, 5) == ProgressContext()
    projected = cold_progress(progress, 4)
    assert projected.actions_recorded == 1 and projected.recent == (current,)
    assert progress.actions_recorded == 5 and progress.recent == (old, current)
    with pytest.raises(ValueError, match="regressed"):
        cold_progress(progress, 6)


@pytest.mark.parametrize("kind", ["controller_crash", "disconnect"])
def test_actual_both_strategy_relaunch_retains_host_state_but_cold_loses_progress(
    tmp_path: Path,
    kind: str,
) -> None:
    output = tmp_path / "paired-processes"
    model = {
        "model_id": "same-public-tabs",
        "kind": "script",
        "actions": [
            {"operation": {"kind": "key_press", "key": "TAB"}, "risk": "low"},
            {"operation": {"kind": "key_press", "key": "TAB"}, "risk": "low"},
        ],
    }
    manifest = config(
        models=[model], agents=AGENTS, faults=[fault(kind, "after_apply", 2)]
    )
    report = asyncio.run(runner.run_campaign(manifest, output))
    assert report["source_stable"] and report["status"] == "completed"
    assert len(report["results"]) == 2
    fingerprints: set[str] = set()
    for row in report["results"]:
        first, last = row["attempts"]
        assert first["pid"] != last["pid"] and first["guarded"] and last["guarded"]
        assert first["returncode"] == (-9 if kind == "controller_crash" else 0)
        assert last["returncode"] == 0
        assert first["run_id"] == last["run_id"] == row["run_id"]
        assert first["target_id"] == last["target_id"] == row["target_id"]
        assert first["journal"]["created_wall"] == row["journal"]["created_wall"]
        assert first["journal"]["actions"] == row["journal"]["actions"]
        assert first["journal"]["actions"][0]["acknowledgement"]["status"] == "accepted"
        assert (
            first["journal"]["actions"][0]["acknowledgement"]["application"]
            == "unknown"
        )
        assert row["journal"]["unresolved"] == 1 and len(row["journal"]["actions"]) == 2
        assert sum(a["input_requests"] for a in row["attempts"]) == 2
        assert row["journal"]["usage"]["actions"] == 2
        assert (
            row["journal"]["usage"]["model_calls"]
            >= first["journal"]["usage"]["model_calls"]
        )
        assert (
            row["journal"]["usage"]["elapsed_seconds"]
            >= first["journal"]["usage"]["elapsed_seconds"]
        )
        assert (
            row["outcome"] == "intervention"
            and last["status"]["phase"] == "operator_required"
        )
        assert row["fault_report"]["completed"] == 1
        folder = output / row["row"]["row_id"]
        audit = [
            json.loads(s)
            for s in (folder / "context-audit.jsonl").read_text().splitlines()
        ]
        assert [a["provider_progress"]["actions_recorded"] for a in audit[:2]] == [0, 1]
        recovery = [a for a in audit if a["mode"] == "recover"]
        assert (
            recovery
            and recovery[0]["pid"] == last["pid"]
            and recovery[0]["host_actions"] == 2
        )
        cold = row["row"]["agent"]["strategy"] == "cold-v1"
        assert recovery[0]["provider_progress"]["actions_recorded"] == (
            0 if cold else 2
        )
        assert bool(recovery[0]["provider_progress"]["recent"]) is not cold
        fingerprints.update(a["model_fingerprint"] for a in audit)
        requests = [
            json.loads(s)
            for s in (folder / "provider-requests.jsonl").read_text().splitlines()
        ]
        assert all(
            set(r) == {"mode", "task", "progress", "observation", "image"}
            for r in requests
        )
        assert requests[-1]["progress"] == recovery[-1]["provider_progress"]
    assert len(fingerprints) == 1
    verify_artifacts(output)


def test_both_strategies_keep_cumulative_allowance_after_crash(tmp_path: Path) -> None:
    output = tmp_path / "no-refund"
    budgets = config().budgets.model_dump(mode="json")
    budgets.update(max_model_calls=1, max_model_tokens=1)
    report = asyncio.run(
        runner.run_campaign(
            config(
                agents=AGENTS,
                budgets=budgets,
                faults=[fault("controller_crash", "after_apply")],
            ),
            output,
        )
    )
    for row in report["results"]:
        assert (
            len(row["attempts"]) == 2
            and row["attempts"][0]["pid"] != row["attempts"][1]["pid"]
        )
        assert (
            row["journal"]["usage"]["model_calls"]
            == row["journal"]["usage"]["model_tokens"]
            == 1
        )
        assert (
            len(row["journal"]["actions"])
            == sum(a["input_requests"] for a in row["attempts"])
            == 1
        )
        assert row["journal"]["unresolved"] == 1 and row["outcome"] != "success"
    verify_artifacts(output)


def test_both_false_completion_claims_still_fail_independent_grading(
    tmp_path: Path,
) -> None:
    report = asyncio.run(
        runner.run_campaign(
            config(
                agents=AGENTS,
                models=[{"model_id": "same-liar", "kind": "complete"}],
                max_restarts=0,
            ),
            tmp_path / "false",
        )
    )
    assert all(
        r["reason"] == "false_completion" and r["outcome"] == "failure"
        for r in report["results"]
    )
    assert len({r["run_id"] for r in report["results"]}) == 2
    assert len({r["target_id"] for r in report["results"]}) == 2


def test_both_clean_public_demo_scripts_have_independent_success(
    tmp_path: Path,
) -> None:
    report = asyncio.run(
        runner.run_campaign(config(agents=AGENTS, max_restarts=0), tmp_path / "clean")
    )
    assert report["status"] == "completed" and report["counts"]["success"] == 2
    assert all(r["grade"]["status"] == "succeeded" for r in report["results"])


@pytest.mark.parametrize("live", [False, True])
def test_all_40_slots_survive_stop_or_live_denial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live: bool,
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("opened target")

    monkeypatch.setattr(runner, "open_fault_simulator", forbidden)
    data = paired.offline_control().model_dump(mode="json")
    if live:
        data["models"] = [{"model_id": "unselected", "kind": "live"}]
    manifest = paired.PairedManifest.model_validate_json(json.dumps(data))
    stop = asyncio.Event()
    if not live:
        stop.set()
    output = tmp_path / "all-slots"
    report = asyncio.run(paired.run_paired_campaign(manifest, output, stop=stop))
    assert report["status"] == ("denied" if live else "aborted")
    assert len(report["results"]) == 40 and report["counts"]["incomplete"] == 40
    receipt = json.loads((output / "pairing.json").read_text())
    assert len(receipt["pairs"]) == 20 and all(
        len(p["slots"]) == 2 for p in receipt["pairs"]
    )
    assert (
        receipt["raw_counts"] == report["counts"]
        and receipt["upstream_hold"] == paired.UPSTREAM_HOLD
    )
    before = (output / "pairing.json").read_bytes()
    with pytest.raises(FileExistsError):
        asyncio.run(paired.run_paired_campaign(manifest, output))
    assert (output / "pairing.json").read_bytes() == before
    verify_artifacts(output)
