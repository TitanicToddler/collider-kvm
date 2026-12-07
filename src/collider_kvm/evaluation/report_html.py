"""Static, escaped, self-contained private report. No script or raw embedding."""

import html
import json
from typing import Any

from collider_kvm.evaluation.report_privacy import Privacy

STYLE = """
:root{font-family:system-ui,sans-serif;color:#203244;background:#edf1f4}
*{box-sizing:border-box}body{margin:0;overflow-wrap:anywhere}main{max-width:1400px;margin:auto;padding:32px}
h1{font-size:34px;letter-spacing:-.03em;margin:8px 0}h2{margin:0 0 12px;font-size:23px}
h3{font-size:16px;margin:20px 0 8px}p,li{line-height:1.55}small,.muted{color:#576b7d}
.eyebrow{font-size:12px;font-weight:750;letter-spacing:.12em;text-transform:uppercase}
.hold{background:#fff0cf;border:1px solid #d3ac57;border-left:5px solid #a36517;padding:20px;margin:24px 0}
.badge{display:inline-block;border-radius:4px;background:#8c4815;color:white;padding:4px 10px;font-weight:750}
.cards{display:grid;grid-template-columns:repeat(4,minmax(120px,1fr));gap:12px;margin:18px 0}
.card{padding:16px;background:white;border:1px solid #d5dfe7;border-radius:6px}
.number{font-size:28px;font-weight:700;margin-top:4px}section{background:white;padding:24px;margin:24px 0;border:1px solid #d5dfe7;border-radius:8px}
.scroll{max-width:100%;overflow-x:auto}table{width:100%;min-width:900px;border-collapse:collapse;font-size:13px;overflow-wrap:normal;word-break:normal}th,td{text-align:left;padding:10px 12px;border-bottom:1px solid #e1e7ec;vertical-align:top;white-space:nowrap}
th{background:#f3f6f8;font-size:12px;min-width:6rem;white-space:normal}td.prose{min-width:20rem;max-width:28rem;white-space:normal;overflow-wrap:break-word}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;line-height:1.5;background:#f4f7f9;padding:12px}
details{margin:8px 0}summary{cursor:pointer;font-weight:650}a{color:#145b80}ul{padding-left:22px}
@media(max-width:700px){main{padding:16px}h1{font-size:28px}section{padding:16px}.cards{grid-template-columns:repeat(2,1fr)}}
@media print{body{background:white}main{max-width:none;padding:0}section{break-inside:avoid}details{display:block}}
"""


def render_html(report: dict[str, Any], privacy: Privacy) -> str:
    def e(value: Any) -> str:
        return html.escape(
            privacy.text("Unavailable" if value is None else value), quote=True
        )

    def pretty(value: Any) -> str:
        return e(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False))

    def table(
        headers: list[str],
        rows: list[list[Any]],
        *,
        label: str,
        prose_columns: tuple[int, ...] = (),
    ) -> str:
        return (
            f'<div class="scroll" role="region" aria-label="{e(label)}" tabindex="0"><table aria-label="{e(label)}"><thead><tr>'
            + "".join(f'<th scope="col">{e(h)}</th>' for h in headers)
            + "</tr></thead><tbody>"
            + "".join(
                "<tr>"
                + "".join(
                    f'<td class="{"prose" if index in prose_columns else "value"}">{e(c)}</td>'
                    for index, c in enumerate(cells)
                )
                + "</tr>"
                for cells in rows
            )
            + "</tbody></table></div>"
        )

    def disposition(row: dict[str, Any], raw: dict[str, Any]) -> str:
        status = row.get("derived_record_status")
        if status == "missing_result_record":
            return "Missing result record"
        if status == "archived_record":
            outcome = raw.get("outcome")
            return (
                outcome
                if isinstance(outcome, str) and outcome
                else "Archived record: outcome redacted or unavailable"
            )
        return "Record status unavailable"

    def counts(summary: dict[str, Any], name: str) -> Any:
        return next(
            (
                r.get("count")
                for r in summary.get("raw_outcome_counts", [])
                if isinstance(r, dict) and r.get("outcome") == name
            ),
            None,
        )

    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; base-uri 'none'; form-action 'none'\">",
        f"<title>{e('Private offline evidence report')}</title><style>{STYLE}</style></head><body><main>",
        f'<div class="eyebrow">{e("Collider KVM · archived evidence")}</div><h1>{e("Offline evidence report")}</h1>',
        f'<div class="hold"><span class="badge">{e("PURCHASE HOLD")}</span><h2>{e("The real-model pilot is unperformed")}</h2>',
        f"<p>{e('40 required live slots / 20 pairs remain missing. Actual held-out real-model controller-restart and transport-recovery examples are also missing. Mock results are not the pilot, billing evidence or a readiness decision.')}</p></div>",
        f'<p class="muted">{e("Separate archived cohorts; no pooling repeated deterministic runs, no presumed improvement, no inferred billing. Unavailable is distinct from zero. Raw outcomes and reasons are retained.")}</p>',
        "<details><summary>"
        + e("Inherited correctness and dependency holds")
        + "</summary><ul>"
        + "".join(
            f"<li>{e(item)}</li>" for item in report.get("inherited_limitations", [])
        )
        + "</ul></details>",
    ]
    cohorts = report.get("cohorts", [])
    if not isinstance(cohorts, list):
        cohorts = []
    for index, cohort in enumerate(cohorts):
        if not isinstance(cohort, dict):
            continue
        summary = cohort.get("summary", {})
        if not isinstance(summary, dict):
            summary = {}
        parts.extend(
            [
                f'<section id="cohort-{index}"><div class="eyebrow">{e(cohort.get("role"))}</div><h2>{e(cohort.get("label"))}</h2>',
                f"<p>{e(cohort.get('pooling'))}</p>",
                '<div class="cards">'
                + "".join(
                    f'<div class="card"><small>{e(label)}</small><div class="number">{e(summary.get(key))}</div></div>'
                    for label, key in (
                        ("Requested slots", "requested"),
                        ("Started", "started"),
                        ("Independently graded", "independently_graded"),
                        ("Verified successes", "verified_successes"),
                    )
                )
                + "</div>",
                f"<p><strong>{e('Raw campaign status: ')}</strong>{e(cohort.get('raw_campaign_status'))} · {e('Missing execution: ')}{e(summary.get('missing_execution'))} · {e('Unavailable grades: ')}{e(summary.get('unavailable_grades'))}</p>",
                f'<p class="muted">{e(summary.get("uncertainty"))}</p>',
                f"<p>{e('Verified descriptive fractions: ')}{e(summary.get('verified_fraction_of_requested'))} {e('of requested slots; ')}{e(summary.get('verified_fraction_of_graded'))} {e('of independently graded slots. No live-performance estimate.')}</p>",
            ]
        )
        if cohort.get("curator_note"):
            parts.append(
                f'<div class="hold"><strong>{e("Curator context, not a renderer diagnosis")}</strong><p>{e(cohort["curator_note"])}</p></div>'
            )
        if cohort.get("runner_error") is not None:
            parts.append(
                f"<h3>{e('Campaign-level runner diagnostic')}</h3><pre>"
                + pretty(cohort["runner_error"])
                + "</pre>"
            )
        marginals = cohort.get("marginals", {})
        if isinstance(marginals, dict):
            for dimension, title in (
                ("task", "Task totals"),
                ("fault", "Condition totals"),
            ):
                records = marginals.get(dimension, [])
                cells = []
                for record in records if isinstance(records, list) else []:
                    if not isinstance(record, dict) or not isinstance(
                        record.get("summary"), dict
                    ):
                        continue
                    stat = record["summary"]
                    cells.append(
                        [
                            record.get(dimension),
                            record.get("strategy"),
                            stat.get("requested"),
                            stat.get("started"),
                            stat.get("independently_graded"),
                            stat.get("verified_successes"),
                            stat.get("verified_fraction_of_graded"),
                            stat.get("intervention_outcomes"),
                            stat.get("unavailable_grades"),
                        ]
                    )
                parts.append(
                    f"<h3>{e(title)}</h3>"
                    + table(
                        [
                            "Selection",
                            "Strategy",
                            "Requested",
                            "Started",
                            "Graded",
                            "Verified",
                            "Verified / graded (descriptive)",
                            "Interventions",
                            "Unavailable grades",
                        ],
                        cells,
                        label=title,
                    )
                )
        comparisons = []
        groups = cohort.get("comparisons", [])
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            stat = group.get("summary", {})
            if not isinstance(stat, dict):
                stat = {}
            comparisons.append(
                [
                    group.get("task"),
                    group.get("fault"),
                    group.get("strategy"),
                    stat.get("requested"),
                    stat.get("started"),
                    stat.get("independently_graded"),
                    stat.get("verified_successes"),
                    counts(stat, "failure"),
                    counts(stat, "safe_pause"),
                    counts(stat, "intervention"),
                    counts(stat, "incomplete"),
                    counts(stat, "aborted"),
                ]
            )
        parts.append(
            f"<h3>{e('Per-task and per-fault comparisons')}</h3>"
            + table(
                [
                    "Task",
                    "Condition",
                    "Strategy",
                    "Requested",
                    "Started",
                    "Graded",
                    "Verified",
                    "Failure",
                    "Safe pause",
                    "Intervention",
                    "Incomplete",
                    "Aborted",
                ],
                comparisons,
                label="Per-task and per-fault comparisons",
            )
        )
        resources = summary.get("resources", {})
        if not isinstance(resources, dict):
            resources = {}
        parts.append(
            f"<h3>{e('Available cumulative accounting')}</h3>"
            + table(
                [
                    "Metric",
                    "Available sum",
                    "Maximum",
                    "Rows available / requested",
                    "Provenance and units",
                ],
                [
                    [
                        name,
                        value.get("observed_accounted_sum"),
                        value.get("maximum"),
                        f"{value.get('available_rows')} / {summary.get('requested')}",
                        value.get("unit"),
                    ]
                    for name, value in resources.items()
                    if isinstance(value, dict)
                ],
                label="Available cumulative accounting",
                prose_columns=(4,),
            )
        )
        parts.append(
            f'<p class="muted">{e("Actual billed cost, observed provider tokens, confirmed consequential repeats and actual human approvals are unavailable without their source evidence. Repeated operation intents are not confirmed repeated consequential effects.")}</p>'
        )
        parts.append(
            f"<h3>{e('Recovery and timestamp evidence')}</h3><pre>"
            + pretty(
                {
                    "recovery": summary.get("recovery"),
                    "timestamp_spans": summary.get("latency"),
                }
            )
            + "</pre>"
        )
        parts.append(
            f"<h3>{e('Every requested slot, including failures and missing results')}</h3>"
        )
        slots = cohort.get("rows", [])
        for row_index, row in enumerate(slots if isinstance(slots, list) else []):
            if not isinstance(row, dict):
                continue
            raw = row.get("raw") or {}
            if not isinstance(raw, dict):
                raw = {}
            parts.extend(
                [
                    f'<details id="slot-{index}-{row_index}"><summary>{e(row.get("row_id"))} · {e(row.get("task"))} · {e(row.get("fault"))} · {e(row.get("strategy"))} · {e(disposition(row, raw))}</summary>',
                    f"<p><strong>{e('Raw reason: ')}</strong>{e(raw.get('reason'))} · {e('Execution: ')}{e(raw.get('execution'))}</p>",
                    "<pre>"
                    + pretty(
                        {
                            "raw": raw,
                            "derived_annotations": row.get("annotations"),
                            "metrics": row.get("metrics"),
                        }
                    )
                    + "</pre><ul>",
                ]
            )
            references = row.get("evidence", [])
            for ref in references if isinstance(references, list) else []:
                if not isinstance(ref, dict):
                    continue
                label = f"{ref.get('kind')}: {ref.get('status')} — {ref.get('path') or 'No emitted path'}"
                href = ref.get("href")
                if isinstance(href, str) and href.startswith("file://"):
                    parts.append(
                        f'<li><a href="{e(href)}" rel="noreferrer">{e(label)}</a> ({e("private raw evidence; not embedded or exported")})</li>'
                    )
                else:
                    parts.append(f"<li>{e(label)}</li>")
            parts.append("</ul></details>")
        parts.append(
            "<details><summary>"
            + e("Archived source/configuration and read receipts")
            + "</summary><pre>"
            + pretty(
                {
                    k: cohort.get(k)
                    for k in (
                        "provenance",
                        "manifest",
                        "source_reported_counts",
                        "pair_denominator",
                    )
                }
            )
            + "</pre></details></section>"
        )
    # A rule may suppress/rename schema fields. Preserve a complete sanitized
    # representation as a fallback, rather than dropping records or rendering raw.
    parts.append(
        "<details><summary>"
        + e("Complete sanitized report data")
        + "</summary><pre>"
        + pretty(report)
        + "</pre></details>"
    )
    parts.append(
        f'<p class="muted">{e(report.get("retention"))}</p></main></body></html>'
    )
    return "".join(parts)
