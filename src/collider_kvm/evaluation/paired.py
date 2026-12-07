"""Frozen offline comparison mechanics; raw upstream outcomes are authoritative."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, ClassVar, Self

from pydantic import model_validator

from collider_kvm.evaluation.manifest import (
    AgentConfig,
    EvaluationManifest,
    FaultCase,
    MatrixRow,
    ModelConfig,
)
from collider_kvm.evaluation.runner import run_campaign, write_json
from collider_kvm.simulator.faults import FaultEvent

TASKS = ("persist-setting", "setup-wizard", "boot-entry", "synthetic-install")
UPSTREAM_HOLD = {
    "issue": "PRO-325",
    "finding": "F1/P3",
    "head": "8ae304664ab8422de2357198be46dc1d5cf4a70b",
    "status": "HELD after three exhausted review rounds; not corrected or waived",
    "limitation": "Empty/uncommitted startup journal final collection can overwrite an established cancellation outcome or promote an actual budget deadline to campaign infrastructure error.",
    "accounting": "Retain original raw classifications and every requested slot, including affected runs. No normalization, filtering, or green acceptance claim.",
    "other_dependency": "PRO-324 / PR #10: D3/D4 live connection/activation/compatibility UNFULFILLED",
}


def conditions() -> tuple[FaultCase, ...]:
    return (
        FaultCase(fault_id="clean"),
        FaultCase(
            fault_id="controller-crash",
            events=(
                FaultEvent(
                    event_id="interruption",
                    kind="controller_crash",
                    phase="after_apply",
                    occurrence=2,
                ),
            ),
        ),
        FaultCase(
            fault_id="post-effect-disconnect",
            events=(
                FaultEvent(
                    event_id="interruption",
                    kind="disconnect",
                    phase="after_apply",
                    occurrence=2,
                ),
            ),
        ),
        FaultCase(
            fault_id="stale-video",
            events=(
                FaultEvent(
                    event_id="video",
                    kind="stale_frame",
                    phase="before_observe",
                    occurrence=2,
                ),
            ),
        ),
        FaultCase.model_validate_json(
            json.dumps(
                {
                    "fault_id": "resolution-change",
                    "events": [
                        {
                            "event_id": "video",
                            "kind": "resolution",
                            "phase": "before_observe",
                            "occurrence": 3,
                            "geometry": {
                                "native": {"width": 640, "height": 480},
                                "preview": {"width": 320, "height": 240},
                            },
                        }
                    ],
                }
            )
        ),
    )


class PairedManifest(EvaluationManifest):
    paired_version: ClassVar[str] = "paired-offline-v1"

    @model_validator(mode="after")
    def frozen_design(self) -> Self:
        if tuple(t.kind for t in self.tasks) != TASKS or any(
            t.variant != "dev-classic" for t in self.tasks
        ):
            raise ValueError("comparison requires the frozen four development tasks")
        if self.faults != conditions():
            raise ValueError("comparison requires the frozen five conditions/timings")
        if self.agents != (
            AgentConfig(agent_id="cold", strategy="cold-v1"),
            AgentConfig(),
        ):
            raise ValueError("comparison requires exactly cold-v1 and durable-v1")
        if len(self.models) != 1 or len(self.seeds) != 1 or self.max_restarts != 1:
            raise ValueError(
                "offline control requires one shared model/seed and one restart"
            )
        return self


def pair_design_id(manifest: PairedManifest, row: MatrixRow) -> str:
    """Additional full-config identity; preserve the inherited raw row/pair IDs."""
    common = {
        **row.model_dump(mode="json", exclude={"agent", "row_id", "pair_id"}),
        "budgets": manifest.budgets.model_dump(mode="json"),
        "max_steps": manifest.max_steps,
        "max_restarts": manifest.max_restarts,
        "max_campaign_seconds": manifest.max_campaign_seconds,
        "protocol": manifest.paired_version,
    }
    return hashlib.sha256(json.dumps(common, sort_keys=True).encode()).hexdigest()


def offline_control() -> PairedManifest:
    return PairedManifest.model_validate_json(
        json.dumps(
            {
                "experiment_id": "paired-offline-control-v1",
                "tasks": [{"kind": kind} for kind in TASKS],
                "seeds": [7],
                "faults": [f.model_dump(mode="json") for f in conditions()],
                "models": [
                    ModelConfig(
                        model_id="visible-button-v1", kind="visible-button"
                    ).model_dump(mode="json")
                ],
                "agents": [
                    {"agent_id": "cold", "strategy": "cold-v1"},
                    {"agent_id": "durable", "strategy": "durable-v1"},
                ],
                "budgets": {
                    "max_actions": 4,
                    "max_duration_seconds": 12.0,
                    "max_model_calls": 8,
                    "max_model_tokens": 8,
                    "max_cost_usd": 0.0,
                },
                "max_steps": 4,
                "max_restarts": 1,
                "max_campaign_seconds": 300.0,
            }
        )
    )


def record_pairs(output: Path, manifest: PairedManifest) -> None:
    """Reference all raw slots, never rewrite their outcomes or denominator."""
    report_path = output / "report.json"
    if not report_path.is_file():
        return
    report = json.loads(report_path.read_text())
    pairs: dict[str, list[dict[str, Any]]] = {}
    for row in report["results"]:
        selection = row["row"]
        pairs.setdefault(selection["pair_id"], []).append(
            {
                "row_id": selection["row_id"],
                "strategy": selection["agent"]["strategy"],
                "pair_design_id": pair_design_id(
                    manifest, MatrixRow.model_validate_json(json.dumps(selection))
                ),
                "execution": row["execution"],
                "outcome": row["outcome"],
                "reason": row["reason"],
                "raw_evidence": row["evidence"],
            }
        )
    write_json(
        output / "pairing.json",
        {
            "paired_version": manifest.paired_version,
            "purpose": "OFFLINE software mechanics, not the budgeted live pilot",
            "requested_slots": 40,
            "requested_pairs": 20,
            "raw_campaign_status": report["status"],
            "raw_counts": report["counts"],
            "pairs": [{"pair_id": key, "slots": slots} for key, slots in pairs.items()],
            "expansion_plan": {
                "requires_pilot_review": True,
                "execute_automatically": False,
                "seeds": [7, 8, 9, 10, 11],
                "slots": 200,
                "pairs": 100,
            },
            "upstream_hold": UPSTREAM_HOLD,
        },
    )
    write_json(
        output / "paired-artifacts.json",
        {
            "files": [
                {
                    "path": str(path.relative_to(output)),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
                for path in sorted(output.rglob("*"))
                if path.is_file()
                and not path.is_symlink()
                and path.name != "paired-artifacts.json"
            ]
        },
    )


async def run_paired_campaign(
    manifest: PairedManifest,
    output: Path,
    *,
    stop: asyncio.Event | None = None,
) -> dict[str, Any]:
    manifest = PairedManifest.model_validate(manifest)
    if output.exists():
        raise FileExistsError(output)
    try:
        return await run_campaign(manifest, output, stop=stop)
    finally:
        record_pairs(output, manifest)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Guarded OFFLINE paired mechanics; no live pilot"
    )
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest = PairedManifest.model_validate_json(args.manifest.read_bytes())
    report = asyncio.run(run_paired_campaign(manifest, args.output))
    print(
        json.dumps(
            {
                "status": report["status"],
                "counts": report["counts"],
                "slots": len(report["results"]),
                "purpose": "offline control only",
                "upstream_hold": UPSTREAM_HOLD,
            }
        )
    )
    return 0 if report["status"] == "completed" else 2
