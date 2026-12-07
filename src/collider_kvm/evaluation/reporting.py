"""Reproducible private derived reports; archived evaluator results stay raw."""

import argparse
import hashlib
import json
import os
import subprocess
from itertools import product
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from collider_kvm.contracts.base import ContractModel
from collider_kvm.evaluation.report_metrics import (
    nonnegative,
    obj,
    row_metrics,
    summarize,
)
from collider_kvm.evaluation.report_privacy import (
    EvidenceTree,
    Privacy,
    ReportError,
    no_links,
    spec_bytes,
    strict_json,
)

TASKS = ("persist-setting", "setup-wizard", "boot-entry", "synthetic-install")
CONDITIONS = (
    "clean",
    "controller-crash",
    "post-effect-disconnect",
    "stale-video",
    "resolution-change",
)
STRATEGIES = ("cold-v1", "durable-v1")
INHERITED = (
    "PRO-326 offline delta accepted only; full live pilot and dependencies remain HELD.",
    "PRO-325 F1/P3 remains uncorrected after three exhausted review rounds: incomplete startup journal collection can overwrite cancellation or promote a deadline to campaign error. Raw classifications are retained; derived annotations are not fixes or acceptance.",
    "PRO-324 actual live connection/activation/compatibility and D3/D4 remain UNFULFILLED.",
    "Offline restarted workers reach recovery/intervention, not demonstrated new live planning. Provider spies prove context forwarding only.",
)


class CampaignSource(ContractModel):
    label: str = Field(min_length=1, max_length=200)
    directory: str = Field(min_length=1, max_length=2048)
    role: Literal["offline-control", "heldout-mock", "auxiliary-offline"] = (
        "offline-control"
    )
    note: str = Field(default="", max_length=4096)


class ReportSpec(ContractModel):
    report_version: Literal["reports-v1"] = "reports-v1"
    sources: tuple[CampaignSource, ...] = Field(default=(), max_length=8)
    privacy: Privacy = Privacy()

    @model_validator(mode="after")
    def distinct(self) -> "ReportSpec":
        if len({s.label for s in self.sources}) != len(self.sources) or len(
            {s.directory for s in self.sources}
        ) != len(self.sources):
            raise ValueError("duplicate report source identity")
        return self


def expected_slots(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    axes: list[list[Any]] = []
    for name in ("tasks", "seeds", "faults", "models", "agents"):
        axis = manifest.get(name)
        if not isinstance(axis, list) or not axis:
            raise ReportError("manifest matrix axes are unavailable")
        axes.append(axis)
    if math_product([len(axis) for axis in axes]) > 256:
        raise ReportError("manifest matrix exceeds report limit")
    return [
        dict(zip(("task", "seed", "fault", "model", "agent"), values, strict=True))
        for values in product(*axes)
    ]


def math_product(values: list[int]) -> int:
    result = 1
    for value in values:
        result *= value
    return result


def provenance(tree: EvidenceTree, raw: dict[str, Any]) -> dict[str, Any]:
    reference = raw.get("source")
    if not isinstance(reference, str):
        return {"status": "unavailable"}
    try:
        data = obj(tree.json(reference))
    except (OSError, ValueError):
        return {"status": "unavailable"}
    return {
        "status": "archived",
        **{
            key: data.get(key)
            for key in (
                "commit",
                "tree",
                "dirty",
                "diff_sha256",
                "lock_sha256",
                "fixture_sha256",
                "task_version",
                "fault_version",
                "runner_version",
                "python",
                "platform",
            )
        },
        "source_stable": raw.get("source_stable"),
    }


def campaign(
    root: EvidenceTree, source: CampaignSource, privacy: Privacy
) -> tuple[dict[str, Any], EvidenceTree]:
    tree = EvidenceTree(root.path(source.directory))
    manifest = obj(tree.json("manifest.json"))
    raw = obj(tree.json("report.json"))
    selections = expected_slots(manifest)
    if source.role == "offline-control":
        if (
            tuple(obj(t).get("kind") for t in manifest["tasks"]) != TASKS
            or tuple(obj(f).get("fault_id") for f in manifest["faults"]) != CONDITIONS
            or tuple(obj(a).get("strategy") for a in manifest["agents"]) != STRATEGIES
            or len(manifest["seeds"]) != 1
            or manifest["seeds"] != [7]
            or len(manifest["models"]) != 1
            or len(selections) != 40
        ):
            raise ReportError(
                "offline comparison must retain the frozen 40-slot design"
            )
        required = (
            (None, None, None),
            ("controller_crash", "after_apply", 2),
            ("disconnect", "after_apply", 2),
            ("stale_frame", "before_observe", 2),
            ("resolution", "before_observe", 3),
        )
        for fault, expected in zip(manifest["faults"], required, strict=True):
            events = obj(fault).get("events", [])
            if expected[0] is None:
                if events:
                    raise ReportError("clean condition contains an event")
            elif (
                not isinstance(events, list)
                or len(events) != 1
                or tuple(obj(events[0]).get(k) for k in ("kind", "phase", "occurrence"))
                != expected
            ):
                raise ReportError("frozen fault timing changed")
        geometry = obj(manifest["faults"][-1]["events"][0].get("geometry"))
        if (
            any(obj(t).get("variant") != "dev-classic" for t in manifest["tasks"])
            or obj(geometry.get("native")).get("width") != 640
            or obj(geometry.get("native")).get("height") != 480
            or obj(geometry.get("preview")).get("width") != 320
            or obj(geometry.get("preview")).get("height") != 240
        ):
            raise ReportError("frozen task layout/resolution changed")
    if source.role == "heldout-mock" and not any(
        obj(t).get("variant") == "heldout-console" for t in manifest["tasks"]
    ):
        raise ReportError("held-out example lacks the declared simulator variant")
    if any(
        obj(model).get("kind") not in {"script", "complete", "pause", "visible-button"}
        for model in manifest["models"]
    ):
        raise ReportError(
            "this report scope accepts offline evidence only; live pilot remains missing"
        )
    records = raw.get("results")
    if not isinstance(records, list):
        raise ReportError("campaign result records unavailable")
    by_id = {}
    for record in records:
        row_id = obj(obj(record).get("row")).get("row_id")
        if not isinstance(row_id, str) or row_id in by_id:
            raise ReportError("missing/duplicate row identity")
        by_id[row_id] = obj(record)
    rows = []
    for index, selection in enumerate(selections):
        row_id = f"row-{index:04d}"
        record = by_id.pop(row_id, None)
        if record is not None and any(
            obj(record.get("row")).get(k) != v for k, v in selection.items()
        ):
            raise ReportError(
                "archived row selection disagrees with requested manifest"
            )
        row: dict[str, Any] = {
            "row_id": row_id,
            "pair_id": obj(obj(record).get("row")).get("pair_id"),
            "task": obj(selection["task"]).get("kind"),
            "variant": obj(selection["task"]).get("variant"),
            "fault": obj(selection["fault"]).get("fault_id"),
            "strategy": obj(selection["agent"]).get("strategy"),
            "seed": selection["seed"],
            "selection": selection,
            "raw": None,
            "derived_record_status": "missing_result_record"
            if record is None
            else "archived_record",
            "annotations": [],
            "evidence": [],
            "metrics": None,
        }
        if record is not None:
            row["raw"] = {
                key: record.get(key)
                for key in (
                    "execution",
                    "outcome",
                    "reason",
                    "grade",
                    "journal_status",
                    "errors",
                )
            }
            row["metrics"] = row_metrics(tree, row_id, record)
            elapsed = obj(row["metrics"]["resources"]).get("elapsed_seconds")
            limit = nonnegative(
                obj(manifest.get("budgets")).get("max_duration_seconds")
            )
            if elapsed is not None and limit is not None and elapsed > limit:
                row["annotations"].append(
                    {
                        "kind": "accounted_wall_time_exceeds_limit",
                        "accounted_seconds": elapsed,
                        "limit_seconds": limit,
                        "interpretation": "Source conservative accounting retained. Physical host/clock cause is unknown; this is not a monotonic duration or an F1 diagnosis.",
                    }
                )
            if (
                record.get("journal_status") == "incomplete"
                and record.get("reason") == "journal_unavailable"
            ):
                row["annotations"].append(
                    {
                        "kind": "inherited_F1_possible",
                        "interpretation": "Known upstream classification limitation; original outcome/reason are unchanged and not accepted as correct interruption accounting.",
                    }
                )
            references = [
                (record.get("evidence", f"{row_id}/result.json"), "raw result"),
                (f"{row_id}/fault-report.json", "fault trace"),
                (f"{row_id}/grader-error.log", "grader diagnostic"),
            ]
            for attempt in range(len(record.get("attempts", []))):
                references.extend(
                    (f"{row_id}/attempt-{attempt}/{name}", kind)
                    for name, kind in (
                        ("process.json", "process"),
                        ("rpc.jsonl", "public RPC trace"),
                        ("stderr.log", "worker diagnostic"),
                    )
                )
            row["evidence"] = [
                privacy.reference(tree, ref, kind)
                for ref, kind in references
                if isinstance(ref, str)
            ]
        rows.append(row)
    if by_id:
        raise ReportError(
            "unexpected unplanned rows; refusing to drop them from a denominator"
        )
    groups: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["task"], row["fault"], row["strategy"]), []).append(row)
    marginal_groups: dict[str, dict[tuple[Any, Any], list[dict[str, Any]]]] = {
        "task": {},
        "fault": {},
    }
    for dimension in marginal_groups:
        for row in rows:
            marginal_groups[dimension].setdefault(
                (row[dimension], row["strategy"]), []
            ).append(row)
    result = {
        "label": source.label,
        "role": source.role,
        "curator_note": source.note,
        "note_provenance": "Supplied report context, not measured or diagnosed by renderer",
        "raw_campaign_status": raw.get("status"),
        "runner_error": raw.get("runner_error"),
        "source_reported_counts": raw.get("counts"),
        "manifest": manifest,
        "provenance": provenance(tree, raw),
        "summary": summarize(rows),
        "rows": rows,
        "comparisons": [
            {
                "task": k[0],
                "fault": k[1],
                "strategy": k[2],
                "summary": summarize(values),
            }
            for k, values in groups.items()
        ],
        "marginals": {
            dimension: [
                {dimension: key[0], "strategy": key[1], "summary": summarize(values)}
                for key, values in groups_by_key.items()
            ]
            for dimension, groups_by_key in marginal_groups.items()
        },
        "pair_denominator": {
            "requested": len(selections) // 2
            if source.role == "offline-control"
            else None,
            "archived_pair_ids": len(
                {r["pair_id"] for r in rows if r["pair_id"] is not None}
            ),
        },
        "pooling": "Separate cohort. Repeated deterministic writer/parent/CI campaigns are not pooled as independent trials.",
    }
    return result, tree


def reporter_provenance() -> dict[str, Any]:
    root = Path(__file__).resolve().parents[3]
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=root, text=True
            ).strip()
        )
    except (OSError, subprocess.CalledProcessError):
        commit, dirty = None, None
    return {
        "commit": commit,
        "dirty": dirty,
        "files": [
            {"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted(Path(__file__).parent.glob("report*.py"))
        ],
    }


def generate_report(
    spec: ReportSpec, evidence_root: Path, output: Path
) -> dict[str, Any]:
    from collider_kvm.evaluation.report_html import render_html

    spec = ReportSpec.model_validate(spec)
    root = EvidenceTree(evidence_root)
    destination = no_links(output)
    if destination.exists():
        raise FileExistsError("report destination already exists")
    cohorts: list[dict[str, Any]] = []
    trees: list[EvidenceTree] = []
    for source in spec.sources:
        data, tree = campaign(root, source, spec.privacy)
        if any(previous.root == tree.root for previous in trees):
            raise ReportError(
                "duplicate canonical source; repeated archives are not new trials"
            )
        if destination.is_relative_to(tree.root) or tree.root.is_relative_to(
            destination
        ):
            raise ReportError("derived output must be separate from raw sources")
        cohorts.append(data)
        trees.append(tree)
    planned = [
        dict(
            zip(("task", "fault", "strategy"), values, strict=True),
            seed=7,
            raw=None,
            status="unperformed_required_live_slot",
        )
        for values in product(TASKS, CONDITIONS, STRATEGIES)
    ]
    report = {
        "report_version": "reports-v1",
        "input_configuration_sha256": hashlib.sha256(
            spec.model_dump_json().encode()
        ).hexdigest(),
        "privacy": {
            "private_local_only": True,
            "literal_rules": len(spec.privacy.literals),
            "field_rules": len(spec.privacy.suppress_fields),
            "raw_links_opt_in": spec.privacy.private_evidence_links,
            "raw_artifacts_copied": False,
        },
        "purchase_gate": "HOLD",
        "inherited_limitations": INHERITED,
        "live_pilot": {
            "status": "unperformed",
            "requested": 40,
            "pairs": 20,
            "started": 0,
            "independently_graded": 0,
            "missing": 40,
            "success_count": None,
            "success_rate": None,
            "slots": planned,
        },
        "real_model_heldout_recovery": [
            {"condition": kind, "status": "missing", "result": None}
            for kind in ("controller restart", "transport outage")
        ],
        "expansion": {
            "seeds": [7, 8, 9, 10, 11],
            "slots": 200,
            "pairs": 100,
            "automatic": False,
            "requires": "pilot review and unresolved correctness/live decisions",
        },
        "cohorts": cohorts,
        "reporter_provenance": reporter_provenance(),
        "source_receipts": [
            {
                "label": source.label,
                "files": [
                    spec.privacy.receipt(tree, path, digest)
                    for path, digest in sorted(tree.receipts.items())
                ],
            }
            for source, tree in zip(spec.sources, trees, strict=True)
        ],
        "retention": "Private local ignored evidence through parent review. D6 manual review 2026-10-23; no automatic deletion or upload.",
    }
    clean: dict[str, Any] = spec.privacy.scrub(report)
    json_data = (
        json.dumps(clean, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
        + "\n"
    )
    lines = [
        spec.privacy.scrub(
            {
                "kind": "archived_or_missing_source_slot",
                "cohort": c["label"],
                "campaign": {
                    "raw_status": c["raw_campaign_status"],
                    "runner_error": c["runner_error"],
                },
                **row,
            }
        )
        for c in cohorts
        for row in c["rows"]
    ]
    lines.extend(
        spec.privacy.scrub({"kind": "planned_unperformed_live_slot", **row})
        for row in planned
    )
    jsonl_data = "".join(
        json.dumps(line, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
        for line in lines
    )
    html = render_html(clean, spec.privacy)
    # Recheck all consumed bytes before any derived emission. No raw writes,
    # evaluator calls, SQLite connections or source-copy operation occurs here.
    for tree in trees:
        for read_name, digest in list(tree.receipts.items()):
            if hashlib.sha256(tree.bytes(read_name)).hexdigest() != digest:
                raise ReportError("source changed during reporting")
    destination.mkdir(parents=True, mode=0o700)
    os.chmod(destination, 0o700)
    files = []
    for name, text in (
        ("report.json", json_data),
        ("results.jsonl", jsonl_data),
        ("report.html", html),
    ):
        path = destination / name
        with path.open("x", encoding="utf-8") as stream:
            stream.write(text)
        os.chmod(path, 0o600)
        files.append(
            {"path": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        )
    manifest = destination / "derived-artifacts.json"
    with manifest.open("x", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                spec.privacy.scrub({"report_version": "reports-v1", "files": files}),
                indent=2,
            )
            + "\n"
        )
    os.chmod(manifest, 0o600)
    return clean


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only private OFFLINE evidence report; purchase HOLD"
    )
    parser.add_argument("spec", type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        # Strictly admit bytes first, then keep ContractModel's JSON semantics
        # (including JSON arrays for tuple fields) without coercing schema types.
        document = strict_json(spec_bytes(args.spec))
        spec = ReportSpec.model_validate_json(json.dumps(document, allow_nan=False))
        generate_report(spec, args.root, args.output)
    except (OSError, ValueError, TypeError, RecursionError):
        print(
            '{"report":"not_generated","reason":"invalid_or_unavailable_input_or_destination"}'
        )
        return 2
    print(
        json.dumps(
            spec.privacy.scrub(
                {
                    "report": "generated_private",
                    "purchase_gate": "HOLD",
                    "live_pilot": "unperformed",
                    "missing_live_slots": 40,
                }
            )
        )
    )
    return 0
