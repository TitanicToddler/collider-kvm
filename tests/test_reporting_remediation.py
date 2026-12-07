"""First-review regressions for emitted privacy metadata and readable reports."""

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.evaluation.report_privacy import EvidenceTree
from collider_kvm.evaluation.reporting import generate_report
from tests.test_reporting import snapshot, source, spec, write


def test_missing_row_usage_does_not_select_an_earlier_attempt(tmp_path: Path) -> None:
    directory, raw = source(tmp_path)
    row = raw["results"][0]
    row["attempts"][0]["journal"] = copy.deepcopy(row["journal"])
    row["journal"] = {}
    write(directory / "report.json", raw)
    report = generate_report(spec(), tmp_path, tmp_path / "out")
    metrics = report["cohorts"][0]["rows"][0]["metrics"]
    assert metrics["resources"]["model_calls"] is None
    assert metrics["accounting_snapshots"][0]["usage"]["model_calls"] == 3
    assert metrics["resources"]["steps"] == 2


@pytest.mark.parametrize(
    "pattern,suppressed",
    [("row-0000/*", True), ("campaign/row-0000/*", False), ("ROW-0000/*", False)],
)
def test_campaign_relative_case_sensitive_paths_cover_references_and_receipts(
    tmp_path: Path, pattern: str, suppressed: bool
) -> None:
    directory, raw = source(tmp_path)
    relative = "row-0000/provenance.json"
    raw["source"] = relative
    write(directory / relative, {"commit": "ContentStillContributes"})
    write(directory / "report.json", raw)
    before = snapshot(directory)
    report = generate_report(
        spec(suppress_paths=[pattern], private_evidence_links=True),
        tmp_path,
        tmp_path / "out",
    )
    reference = report["cohorts"][0]["rows"][0]["evidence"][0]
    receipts = report["source_receipts"][0]["files"]
    assert (reference["status"] == "suppressed") == suppressed
    if suppressed:
        assert reference["path"] is reference["href"] is None
        assert any(
            r == {"status": "suppressed", "path": None, "sha256": None}
            for r in receipts
        )
        for path in (tmp_path / "out").iterdir():
            assert relative not in path.read_text()
            assert "row-0000/result.json" not in path.read_text()
    else:
        assert reference["path"] == "row-0000/result.json" and reference["href"]
        assert any(r["path"] == relative for r in receipts)
    assert report["cohorts"][0]["provenance"]["commit"] == "ContentStillContributes"
    assert report["cohorts"][0]["rows"][0]["metrics"]["resources"]["model_calls"] == 3
    assert snapshot(directory) == before


def test_suppressed_provenance_keeps_internal_source_rechecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, raw = source(tmp_path)
    name = "CustomerSecret-provenance.json"
    raw["source"] = raw["results"][0]["evidence"] = name
    write(directory / name, {"commit": "frozen-source"})
    write(directory / "report.json", raw)
    before = snapshot(directory)
    reads: list[str] = []
    original = EvidenceTree.bytes

    def tracked(self: EvidenceTree, relative: str) -> bytes:
        reads.append(relative)
        return original(self, relative)

    monkeypatch.setattr(EvidenceTree, "bytes", tracked)
    report = generate_report(
        spec(suppress_paths=["CustomerSecret-*.json"]), tmp_path, tmp_path / "out"
    )
    assert reads.count(name) == 2
    assert report["cohorts"][0]["rows"][0]["evidence"][0]["status"] == "suppressed"
    assert any(
        r["status"] == "suppressed" for r in report["source_receipts"][0]["files"]
    )
    for path in (tmp_path / "out").iterdir():
        assert name not in path.read_text() and before[name] not in path.read_text()
    assert snapshot(directory) == before


@pytest.mark.parametrize("case", ["absent", "present", "before-first-row"])
def test_campaign_diagnostics_keep_slot_denominators_and_privacy(
    tmp_path: Path, case: str
) -> None:
    directory, raw = source(tmp_path)
    secret = "RunnerPrivate42"
    if case != "absent":
        raw["status"] = "error"
        raw["runner_error"] = {
            "kind": "SourceChanged",
            "message": secret + " <script>alert(1)</script>",
        }
    if case == "before-first-row":
        raw["results"] = []
        raw["counts"] = dict.fromkeys(raw["counts"], 0)
    write(directory / "report.json", raw)
    before = snapshot(directory)
    report = generate_report(spec(literals=[secret]), tmp_path, tmp_path / "out")
    cohort = report["cohorts"][0]
    lines = [
        json.loads(line)
        for line in (tmp_path / "out/results.jsonl").read_text().splitlines()
    ]
    assert len(lines) == 80 and cohort["summary"]["requested"] == 40
    assert all(line["kind"] == "archived_or_missing_source_slot" for line in lines[:40])
    assert cohort["raw_campaign_status"] == raw["status"]
    assert cohort["runner_error"] == (
        None
        if case == "absent"
        else {"kind": "SourceChanged", "message": "█ <script>alert(1)</script>"}
    )
    assert all(
        line["campaign"]["runner_error"] == cohort["runner_error"]
        for line in lines[:40]
    )
    if case == "before-first-row":
        assert cohort["summary"]["started"] == cohort["summary"]["result_records"] == 0
        assert all(row["raw"] is None for row in cohort["rows"])
    for original, row in zip(raw["results"], cohort["rows"], strict=False):
        assert (
            row["raw"]["outcome"] == original["outcome"]
            and row["raw"]["reason"] == original["reason"]
        )
    html = (tmp_path / "out/report.html").read_text()
    assert ("Campaign-level runner diagnostic" in html) == (case != "absent")
    assert "<script>alert(1)</script>" not in html
    for path in (tmp_path / "out").iterdir():
        assert secret not in path.read_text()
    assert snapshot(directory) == before


@pytest.mark.parametrize("field", ["message", "runner_error"])
def test_campaign_diagnostic_fields_can_be_suppressed(
    tmp_path: Path, field: str
) -> None:
    directory, raw = source(tmp_path)
    raw["status"] = "error"
    raw["runner_error"] = {"kind": "SourceChanged", "message": "PrivateDiagnostic42"}
    write(directory / "report.json", raw)
    report = generate_report(spec(suppress_fields=[field]), tmp_path, tmp_path / "out")
    diagnostic = report["cohorts"][0]["runner_error"]
    assert diagnostic == (
        "█" if field == "runner_error" else {"kind": "SourceChanged", "message": "█"}
    )
    for path in (tmp_path / "out").iterdir():
        assert "PrivateDiagnostic42" not in path.read_text()


@pytest.mark.parametrize(
    "privacy,archived_label,missing_label",
    [
        (
            {"suppress_fields": ["raw"]},
            "Archived record: outcome redacted or unavailable",
            "Missing result record",
        ),
        (
            {"literals": ["outcome"]},
            "Archived record: outcome redacted or unavailable",
            "Missing result record",
        ),
        (
            {"literals": ["raw"]},
            "Archived record: outcome redacted or unavailable",
            "Missing result record",
        ),
        (
            {"suppress_fields": ["derived_record_status"]},
            "Record status unavailable",
            "Record status unavailable",
        ),
        (
            {"literals": ["derived_record_status"]},
            "Record status unavailable",
            "Record status unavailable",
        ),
    ],
)
def test_html_archived_redacted_missing_and_unknown_are_distinct(
    tmp_path: Path, privacy: dict[str, Any], archived_label: str, missing_label: str
) -> None:
    source(tmp_path)
    report = generate_report(spec(**privacy), tmp_path, tmp_path / "out")
    html = (tmp_path / "out/report.html").read_text()
    summaries = dict(
        re.findall(r'<details id="slot-0-(\d+)"><summary>(.*?)</summary>', html)
    )
    assert summaries["0"].endswith(spec(**privacy).privacy.text(archived_label))
    assert summaries["6"].endswith(spec(**privacy).privacy.text(missing_label))
    assert len(report["cohorts"][0]["rows"]) == 40
    recovery = html.index("<h3>Recovery and timestamp evidence</h3>")
    slots = html.index(
        "<h3>Every requested slot, including failures and missing results</h3>"
    )
    assert recovery < slots < html.index('<details id="slot-0-0">')


@pytest.mark.parametrize("width", [390, 1440])
def test_tables_have_readable_labels_and_local_scroll(
    tmp_path: Path, width: int
) -> None:
    from playwright.sync_api import sync_playwright

    source(tmp_path)
    generate_report(spec(), tmp_path, tmp_path / "out")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, chromium_sandbox=True)
        context = browser.new_context(
            offline=True,
            service_workers="block",
            viewport={"width": width, "height": 900},
        )
        page = context.new_page()
        report_url = (tmp_path / "out/report.html").as_uri()
        page.route(
            "**/*",
            lambda route: (
                route.continue_() if route.request.url == report_url else route.abort()
            ),
        )
        page.goto(report_url)
        assert page.evaluate("document.body.scrollWidth") == width
        for region in page.get_by_role("region").all():
            geometry = region.evaluate("""el => {
                const table=el.querySelector('table'), cell=table.querySelector('tbody td');
                const range=document.createRange();range.selectNodeContents(cell);
                const headers=[...table.querySelectorAll('th')];
                return {width:el.clientWidth,scroll:el.scrollWidth,
                    cellTextHeight:range.getBoundingClientRect().height,
                    cellStyle:getComputedStyle(cell).whiteSpace,
                    minHeaderWidth:Math.min(...headers.map(h=>h.getBoundingClientRect().width)),
                    maxHeaderHeight:Math.max(...headers.map(h=>h.getBoundingClientRect().height))};
            }""")
            assert geometry["cellStyle"] == "nowrap" and geometry["cellTextHeight"] < 25
            assert (
                geometry["minHeaderWidth"] >= 90 and geometry["maxHeaderHeight"] < 100
            )
            if width == 390:
                assert geometry["scroll"] > geometry["width"]
                assert (
                    region.evaluate("el => {el.scrollLeft=180;return el.scrollLeft}")
                    > 0
                )
        context.close()
        browser.close()
