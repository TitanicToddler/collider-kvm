"""Derived reports preserve raw evidence and refuse privacy/path shortcuts."""

import copy
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.evaluation.report_metrics import timing
from collider_kvm.evaluation.report_privacy import (
    EvidenceTree,
    Privacy,
    ReportError,
    strict_json,
)
from collider_kvm.evaluation.reporting import ReportSpec, generate_report
from tests.test_evaluation_manifest import example


def write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False))


def source(root: Path, name: str = "campaign") -> tuple[Path, dict[str, Any]]:
    directory = root / name
    manifest = json.loads(Path("examples/offline-paired-evaluation.json").read_text())
    rows = example(
        **{
            k: v
            for k, v in manifest.items()
            if k not in {"schema_version", "evaluation_version"}
        }
    ).rows()
    outcomes = (
        "success",
        "failure",
        "safe_pause",
        "intervention",
        "incomplete",
        "aborted",
    )
    results = []
    for index, outcome in enumerate(outcomes):
        record = {
            "row": rows[index].model_dump(mode="json"),
            "execution": "aborted" if outcome == "aborted" else "completed",
            "outcome": outcome,
            "reason": "journal_unavailable" if outcome == "aborted" else "raw reason",
            "grade": None
            if index >= 4
            else {"status": "succeeded" if index == 0 else "in_progress"},
            "journal_status": "incomplete" if index == 5 else "available",
            "evidence": f"row-{index:04d}/result.json",
            "errors": [],
            "attempts": [{"pid": 100 + index, "status": {"steps": 2}, "guarded": True}],
            "journal": {
                "job": {"steps": ["a", "b"]},
                "usage": {
                    "actions": 2,
                    "model_calls": 3,
                    "model_tokens": 3,
                    "cost_microusd": 0,
                    "elapsed_seconds": 449.723 if index == 4 else 1.5,
                },
                "unresolved": 1 if index >= 3 else 0,
                "actions": [
                    {"action": {"operation": {"kind": "key_press", "key": "TAB"}}}
                ]
                * 2,
            },
            "fault_report": {
                "planned": 1 if index >= 2 else 0,
                "pending": [],
                "traces": [{"outcome": "completed", "error_kind": None}]
                if index >= 2
                else [],
            },
        }
        results.append(record)
        write(directory / f"row-{index:04d}/result.json", record)
    report = {
        "results": results,
        "status": "aborted",
        "counts": {o: 1 for o in outcomes},
        "source": "source.json",
        "source_stable": True,
    }
    write(directory / "manifest.json", manifest)
    write(directory / "report.json", report)
    write(
        directory / "source.json",
        {"commit": "frozen-source", "dirty": False, "lock_sha256": "lock-hash"},
    )
    (directory / "run.sqlite").write_bytes(b"incomplete SQLite must not be opened")
    (directory / "run.sqlite-journal").write_bytes(b"original rollback bytes")
    return directory, report


def spec(directory: str = "campaign", **privacy: Any) -> ReportSpec:
    return ReportSpec.model_validate_json(
        json.dumps(
            {
                "sources": [
                    {
                        "label": "source cohort",
                        "directory": directory,
                        "role": "offline-control",
                    }
                ],
                "privacy": privacy,
            }
        )
    )


def snapshot(directory: Path) -> dict[str, str]:
    return {
        str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in directory.rglob("*")
        if p.is_file() and not p.is_symlink()
    }


def test_full_denominator_raw_classifications_and_missing_live_pilot(
    tmp_path: Path,
) -> None:
    directory, raw = source(tmp_path)
    result = generate_report(spec(), tmp_path, tmp_path / "derived")
    cohort = result["cohorts"][0]
    summary = cohort["summary"]
    assert (
        summary["requested"] == 40
        and summary["result_records"] == summary["started"] == 6
    )
    assert summary["independently_graded"] == 4 and summary["missing_execution"] == 34
    assert summary["verified_successes"] == 1
    assert (
        summary["verified_fraction_of_requested"] == 1 / 40
        and summary["verified_fraction_of_graded"] == 1 / 4
    )
    assert {x["outcome"]: x["count"] for x in summary["raw_outcome_counts"]} == {
        o: 1
        for o in (
            "success",
            "failure",
            "safe_pause",
            "intervention",
            "incomplete",
            "aborted",
        )
    }
    for original, derived in zip(raw["results"], cohort["rows"][:6], strict=True):
        assert all(
            derived["raw"][k] == original[k]
            for k in ("execution", "outcome", "reason", "grade")
        )
    assert all(r["raw"] is None for r in cohort["rows"][6:])
    assert cohort["rows"][5]["annotations"][0]["kind"] == "inherited_F1_possible"
    anomaly = cohort["rows"][4]
    assert anomaly["raw"]["outcome"] == "incomplete"
    assert anomaly["annotations"][0]["accounted_seconds"] == 449.723
    assert "unknown" in anomaly["annotations"][0]["interpretation"]
    assert result["purchase_gate"] == "HOLD"
    assert (
        result["live_pilot"]["missing"] == 40
        and result["live_pilot"]["success_rate"] is None
    )
    assert result["live_pilot"]["success_count"] is None
    assert (
        len(result["live_pilot"]["slots"]) == 40
        and result["expansion"]["automatic"] is False
    )
    lines = [
        json.loads(s)
        for s in (tmp_path / "derived/results.jsonl").read_text().splitlines()
    ]
    assert (
        len(lines) == 80
        and sum(r["kind"] == "planned_unperformed_live_slot" for r in lines) == 40
    )
    assert (directory / "report.json").read_text() == json.dumps(
        raw, ensure_ascii=False
    )


def test_accounting_is_cumulative_not_attempt_sum_and_unknown_is_not_zero(
    tmp_path: Path,
) -> None:
    directory, raw = source(tmp_path)
    raw["results"][0]["attempts"].append(
        copy.deepcopy(raw["results"][0]["attempts"][0])
    )
    raw["results"][0]["attempts"][-1]["pid"] = 999
    write(directory / "report.json", raw)
    result = generate_report(spec(), tmp_path, tmp_path / "derived")
    row = result["cohorts"][0]["rows"][0]
    metrics = row["metrics"]
    assert (
        metrics["resources"]["model_calls"] == 3 and metrics["resources"]["steps"] == 2
    )
    assert metrics["recovery"]["actual_relaunches"] == 1
    assert metrics["recovery"]["recorded_assessment_requests"] is None
    assert metrics["consequential_repeats"]["confirmed"] is None
    assert metrics["consequential_repeats"]["repeated_operation_intents"] == 1
    assert (
        metrics["actual_billed_cost"] is None
        and metrics["actual_observed_provider_tokens"] is None
    )
    total = result["cohorts"][0]["summary"]["resources"]["model_calls"]
    assert (
        total["observed_accounted_sum"] == 18
        and total["available_rows"] == 6
        and total["unavailable_rows"] == 34
    )
    assert metrics["timing"]["median_seconds"] is None


def test_read_only_reproducible_and_private_without_sqlite_or_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, _ = source(tmp_path)
    before = snapshot(directory)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("report connected to SQLite")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    for name in ["first", "second"]:
        generate_report(spec(), tmp_path, tmp_path / name)
        assert (tmp_path / name).stat().st_mode & 0o077 == 0
        assert all(p.stat().st_mode & 0o077 == 0 for p in (tmp_path / name).iterdir())
        assert len(list((tmp_path / name).iterdir())) == 4
    assert snapshot(directory) == before
    assert snapshot(tmp_path / "first") == snapshot(tmp_path / "second")
    assert "image_png" not in (tmp_path / "first/report.json").read_text()
    before_output = snapshot(tmp_path / "first")
    with pytest.raises(FileExistsError):
        generate_report(spec(), tmp_path, tmp_path / "first")
    assert snapshot(tmp_path / "first") == before_output


def test_redaction_covers_all_formats_fields_labels_and_paths(tmp_path: Path) -> None:
    token = "SecretCode99"
    special = 'Private<&"\nα'
    directory, raw = source(tmp_path, token + "-campaign")
    raw["results"][0]["reason"] = token + special
    raw["results"][0]["evidence"] = "row-0000/SecretCode99.json"
    raw["counts"][token] = token
    write(directory / "report.json", raw)
    data = {
        "sources": [
            {
                "label": f"{token}<script>window.bad=1</script>",
                "directory": token + "-campaign",
                "note": special,
            }
        ],
        "privacy": {
            "literals": [token, special],
            "suppress_fields": ["reason"],
            "private_evidence_links": True,
        },
    }
    result = generate_report(
        ReportSpec.model_validate_json(json.dumps(data)), tmp_path, tmp_path / "derived"
    )
    for path in (tmp_path / "derived").iterdir():
        text = path.read_text()
        assert token.casefold() not in text.casefold() and special not in text
    row = result["cohorts"][0]["rows"][0]
    assert row["raw"]["reason"] == "█"
    assert all(r["href"] is None for r in row["evidence"])
    html = (tmp_path / "derived/report.html").read_text()
    assert "<script>window.bad=1</script>" not in html
    assert "&lt;script&gt;window.bad=1&lt;/script&gt;" in html
    assert "default-src &#x27;none&#x27;" not in html  # fixed CSP, not untrusted data
    assert "default-src 'none'" in html and "<script" not in html


@pytest.mark.parametrize(
    "value",
    [
        "../escape",
        "/absolute",
        "a/../../escape",
        "a//b",
        "http://host/file",
        "a\\b",
        "a/%2e%2e/b",
    ],
)
def test_evidence_paths_cannot_escape_or_be_urls(tmp_path: Path, value: str) -> None:
    tree = EvidenceTree(tmp_path)
    with pytest.raises(ReportError):
        tree.path(value)
    assert (
        Privacy(private_evidence_links=True).reference(tree, value, "trace")["status"]
        == "blocked"
    )


def test_symlink_sources_and_output_and_links_are_rejected(tmp_path: Path) -> None:
    directory, _ = source(tmp_path)
    (tmp_path / "alias").symlink_to(directory, target_is_directory=True)
    with pytest.raises(ReportError):
        generate_report(spec("alias"), tmp_path, tmp_path / "out")
    (tmp_path / "output-alias").symlink_to(directory, target_is_directory=True)
    with pytest.raises(ReportError):
        generate_report(spec(), tmp_path, tmp_path / "output-alias")
    with pytest.raises(ReportError):
        generate_report(spec(), tmp_path, directory / "inside")
    (directory / "linked.json").symlink_to(tmp_path / "outside.json")
    ref = Privacy(private_evidence_links=True).reference(
        EvidenceTree(directory), "linked.json", "trace"
    )
    assert ref["status"] == "blocked" and ref["href"] is None
    (directory / "report.json").rename(directory / "original.json")
    (directory / "report.json").symlink_to(directory / "original.json")
    with pytest.raises(ReportError):
        generate_report(spec(), tmp_path, tmp_path / "out")


def test_private_evidence_links_are_opt_in_and_type_bounded(tmp_path: Path) -> None:
    directory, _ = source(tmp_path)
    tree = EvidenceTree(directory)
    path = "row-0000/result.json"
    assert Privacy().reference(tree, path, "result")["href"] is None
    assert (
        Privacy(private_evidence_links=True).reference(tree, path, "result")["href"]
        == tree.path(path).as_uri()
    )
    assert (
        Privacy(private_evidence_links=True).reference(tree, "run.sqlite", "database")[
            "href"
        ]
        is None
    )
    assert (
        Privacy(
            suppress_paths=("row-*/result.json",), private_evidence_links=True
        ).reference(tree, path, "result")["status"]
        == "suppressed"
    )


@pytest.mark.parametrize("corruption", ["duplicate", "unplanned", "selection"])
def test_corrupt_source_is_rejected_without_dropping_rows(
    tmp_path: Path, corruption: str
) -> None:
    directory, raw = source(tmp_path)
    if corruption == "duplicate":
        raw["results"].append(copy.deepcopy(raw["results"][0]))
    elif corruption == "unplanned":
        extra = copy.deepcopy(raw["results"][0])
        extra["row"]["row_id"] = "row-9999"
        raw["results"].append(extra)
    else:
        raw["results"][0]["row"]["seed"] = 123
    write(directory / "report.json", raw)
    before = snapshot(directory)
    with pytest.raises(ReportError):
        generate_report(spec(), tmp_path, tmp_path / "out")
    assert not (tmp_path / "out").exists() and snapshot(directory) == before


def test_empty_evidence_reports_unperformed_rates_as_unavailable(
    tmp_path: Path,
) -> None:
    report = generate_report(ReportSpec(), tmp_path, tmp_path / "out")
    assert report["cohorts"] == [] and report["live_pilot"]["success_count"] is None
    assert (
        report["live_pilot"]["success_rate"] is None
        and report["purchase_gate"] == "HOLD"
    )


@pytest.mark.parametrize(
    "after,reply",
    [
        ("2026-10-23T00:00:00.250+00:00", "reply"),
        ("2026-10-22T23:59:59+00:00", "reply"),
        (None, "error"),
    ],
)
def test_timestamp_spans_require_actual_matching_evidence(
    tmp_path: Path, after: str | None, reply: str
) -> None:
    def envelope(method: str, payload: Any, index: int) -> dict[str, Any]:
        return {
            "epoch": "test",
            "request_id": index,
            "method": method,
            "payload": json.dumps(payload),
        }

    messages = [
        {"from_agent": envelope("observe", {}, 1)},
        {
            "to_agent": envelope(
                "reply",
                {"observation_id": "view", "received_at": "2026-10-23T00:00:00+00:00"},
                1,
            )
        },
        {
            "from_agent": envelope(
                "send", {"action_id": "action", "observation_id": "view"}, 2
            )
        },
        {
            "to_agent": envelope(
                reply, {"action_id": "action", "acknowledged_at": after}, 2
            )
        },
    ]
    path = tmp_path / "row-0000/attempt-0/rpc.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(m) + "\n" for m in messages))
    result = timing(EvidenceTree(tmp_path), "row-0000", [{}])
    if after and "00:00:00.250" in after:
        assert result["median_seconds"] == 0.25 and result["sample_count"] == 1
    else:
        assert (
            result["median_seconds"] is None
            and result["unavailable_or_invalid_spans"] == 1
        )


def test_strict_json_duplicate_and_nonfinite_rejected() -> None:
    for value in ['{"a":1,"a":2}', '{"a":NaN}']:
        with pytest.raises(ReportError):
            strict_json(value)


def test_redacted_key_collisions_preserve_values() -> None:
    redacted = Privacy(literals=("alpha", "bravo")).scrub({"alpha": 1, "bravo": 2})
    assert len(redacted) == 2 and set(redacted.values()) == {1, 2}


def test_missing_grade_never_promotes_claimed_success(tmp_path: Path) -> None:
    directory, raw = source(tmp_path)
    raw["results"][0]["grade"] = None
    write(directory / "report.json", raw)
    result = generate_report(spec(), tmp_path, tmp_path / "out")
    cohort = result["cohorts"][0]
    assert cohort["rows"][0]["raw"]["outcome"] == "success"
    assert cohort["summary"]["source_success_outcomes"] == 1
    assert cohort["summary"]["verified_successes"] == 0
    assert cohort["summary"]["independently_graded"] == 3


def test_source_changes_abort_before_emission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source(tmp_path)
    original = EvidenceTree.bytes
    counts: dict[str, int] = {}

    def changing(self: EvidenceTree, relative: str) -> bytes:
        result = original(self, relative)
        counts[relative] = counts.get(relative, 0) + 1
        return (
            result + b" "
            if relative == "manifest.json" and counts[relative] > 1
            else result
        )

    monkeypatch.setattr(EvidenceTree, "bytes", changing)
    with pytest.raises(ReportError, match="changed"):
        generate_report(spec(), tmp_path, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_case_insensitive_path_suppression_blocks_opt_in_links(tmp_path: Path) -> None:
    directory, _ = source(tmp_path)
    ref = Privacy(suppress_fields=("PATH",), private_evidence_links=True).reference(
        EvidenceTree(directory), "row-0000/result.json", "result"
    )
    assert ref["status"] == "suppressed" and ref["path"] is ref["href"] is None


@pytest.mark.parametrize("change", ["timing", "seed", "layout", "live"])
def test_frozen_control_design_cannot_be_reinterpreted(
    tmp_path: Path, change: str
) -> None:
    directory, raw = source(tmp_path)
    manifest = json.loads((directory / "manifest.json").read_text())
    if change == "timing":
        manifest["faults"][1]["events"][0]["occurrence"] = 3
    elif change == "seed":
        manifest["seeds"] = [9]
    elif change == "layout":
        manifest["tasks"][0]["variant"] = "heldout-console"
    else:
        manifest["models"][0]["kind"] = "live"
    write(directory / "manifest.json", manifest)
    # Align embedded selections too, so rejection is the design/scope boundary.
    for row in raw["results"]:
        if change == "timing" and row["row"]["fault"]["fault_id"] == "controller-crash":
            row["row"]["fault"] = manifest["faults"][1]
        elif change == "seed":
            row["row"]["seed"] = 9
        elif change == "layout":
            row["row"]["task"] = manifest["tasks"][0]
        elif change == "live":
            row["row"]["model"] = manifest["models"][0]
    write(directory / "report.json", raw)
    with pytest.raises(ReportError):
        generate_report(spec(), tmp_path, tmp_path / "out")


def test_nonregular_source_is_never_read(tmp_path: Path) -> None:
    import os

    os.mkfifo(tmp_path / "fifo.json")
    with pytest.raises(ReportError):
        EvidenceTree(tmp_path).bytes("fifo.json")


def test_offline_browser_escapes_injection_and_loads_no_external_resources(
    tmp_path: Path,
) -> None:
    from playwright.sync_api import sync_playwright

    source(tmp_path)
    data = spec().model_dump(mode="json")
    data["sources"][0]["label"] = (
        '<img src="https://invalid.example/secret" onerror="window.bad=1">'
    )
    generate_report(
        ReportSpec.model_validate_json(json.dumps(data)), tmp_path, tmp_path / "out"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, chromium_sandbox=True)
        context = browser.new_context(
            offline=True,
            service_workers="block",
            viewport={"width": 390, "height": 900},
        )
        page = context.new_page()
        requests: list[str] = []
        page.on("request", lambda request: requests.append(request.url))
        page.goto((tmp_path / "out/report.html").as_uri())
        assert page.locator("script,img,iframe").count() == 0
        assert (
            page.get_by_role(
                "heading", name="Offline evidence report", exact=True
            ).count()
            == 1
        )
        assert page.evaluate("typeof window.bad") == "undefined"
        assert page.evaluate("document.body.scrollWidth") == 390
        assert all(url.startswith("file://") for url in requests)
        context.close()
        browser.close()
