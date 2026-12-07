# Private offline evidence reports

PRO-327 adds a read-only report generator above frozen PRO-326/PR #12 at
`8838554163151d15b932e2594b3c36a61cb233fb`. Its offline delta was accepted; full
issue/live-pilot completion and dependencies remain held. PRO-325/PR #11 still
has P3 F1 after three exhausted reviews: incomplete startup-journal collection
can overwrite cancellation or promote an actual deadline to campaign error.
Reporting does not fix, normalize, filter or relabel that defect. Its raw outcome
and reason remain beside a separate inherited-limitation annotation. Correcting
or re-reviewing it requires separate human review-boundary authorization.
PRO-324/D3/D4 live connection, activation and compatibility remain unfulfilled.
All original criteria and dependencies are unchanged; parent owns acceptance.

## Reproduce a report

After the pinned offline setup, run these explicit source-generation commands
separately from reporting, using fresh output directories:

```sh
uv run --locked --offline python scripts/offline_paired_evaluation.py examples/offline-paired-evaluation.json --output runs/paired-offline-control
uv run --locked --offline python scripts/offline_evaluation.py examples/heldout-report-evaluation.json --output runs/heldout-report-example
uv run --locked --offline python scripts/offline_report.py examples/offline-report.json --root . --output artifacts/my-private-report
```

The reporter never runs an evaluator, opens/migrates SQLite, reconnects a target,
rewrites source results or copies raw artifacts. It consumes archived JSON and
RPC metadata only. Output is `report.json`, `results.jsonl`, `report.html` and
`derived-artifacts.json`, in a new private local directory. Regeneration with
the same logical input/configuration and reporter source produces identical
bytes. Existing destinations and destinations inside/above raw source folders
are rejected. Source bytes are rechecked before output. Files use `0600` and the
output directory `0700`; choose ignored `artifacts/` or `runs/` storage.

The heldout-console source is deliberately an unverified-completion **mock
negative control** on a separate layout variant. Its independent failure is
useful reporting evidence, not learned-policy generalization or real-model
controller-restart/transport-recovery performance.

## Sources, coverage and raw classifications

The strict `reports-v1` specification selects distinct campaign directories
relative to `--root`, labels, roles and optional curator notes. A role is either the
frozen offline paired control, a heldout-console mock example, or auxiliary
offline evidence. Live/unknown model evidence is outside this implementation.
The paired role checks four development tasks, five original fault timings,
two strategies and seed 7. It preserves 40 slots / 20 pairs; expansion stays a
review-contingent five-seed/200-slot plan, never an automatic run.

Each cohort is separate. Parent, writer and CI runs of deterministic mock
controls are not pooled as independent trials or substituted for each other.
Original counts, outcomes, reasons, grading availability and source identities
remain visible. Requested slots absent from a truncated archive get an explicit
derived missing-record entry with **no invented raw outcome**. Not-started,
incomplete, aborted, safe-pause and intervention records remain in denominators.
Unplanned/duplicate IDs or inconsistent selections cause admission failure;
they are not silently dropped. Comparisons include task/strategy and condition/
strategy marginals plus the complete task/condition/strategy cube. Overlapping
tables do not represent additional executions.

Campaign-level `runner_error` kind/message is retained separately from per-row
reasons. JSONL repeats that campaign context on existing source-slot records;
it adds no metadata rows or rollout denominators. An error before the first row
still retains every requested slot as missing, without invented raw outcomes.

Every report prominently states **PURCHASE HOLD** and the missing real-model
pilot: 40 requested live slots / 20 pairs, zero started, 40 missing, with success
counts/rates **unavailable**, not fabricated zero performance. JSONL includes
explicit planned/unperformed placeholders, separately tagged from source slots.
Actual held-out real-model restart and transport examples remain missing even
when a separate held-out mock example exists. The report is not PRO-328's
readiness decision and does not authorize any live/paid pilot or hardware work.

## Metrics and their limits

| Field | Meaning |
| --- | --- |
| Requested / records / started / independently graded | Separate coverage denominators; a record may exist without execution or grading |
| Raw success outcomes | Unchanged source classifications, including any inherited correctness limitation |
| Verified successes | Source success plus a recorded independent `succeeded` grade; claims alone are insufficient |
| Fractions of requested / graded | Descriptive archived fractions; unavailable for unperformed evidence |
| Uncertainty | Missing/ungraded coverage stays explicit; fixed deterministic controls/shared seeds/fixed order do not justify an inferential performance interval or improvement estimate |
| Steps/actions/calls/tokens/cost | Archived row-level journal collection (steps may use final worker status), summed once per row with availability counts; no selection or summation of earlier per-attempt snapshots |
| Fake cost units | Accounted/reserved micro-USD units; actual billed currency and observed provider token usage remain unavailable |
| Elapsed seconds | Conservative source wall-clock accounting including downtime; not whole-command monotonic duration |
| Timestamp spans | Correlated observation-receipt to ACK timestamps, including inference/preparation/dispatch; not transport-only latency; missing/invalid/negative spans are unavailable |
| Recovery | Actual planned/delivered events, proven distinct worker PIDs, recorded assessment requests, final phase and independent outcome; no causal performance inference |
| Human intervention | Source intervention outcomes and required gates; actual human approvals are unavailable without their evidence |
| Consequential repeats | Confirmed count unavailable without host-verified effect/repeat evidence. Matching operation intents are reported separately and prove neither application nor consequential repeats |

Per-attempt creation/usage snapshots remain separate from row-level final
collection. A later conservative elapsed-time tick is retained rather than
reconciled away. Accounted time exceeding a cap receives a derived annotation;
the reporter does not diagnose host sleep, clock changes or other physical
causes. Optional curator notes are labeled supplied context, not renderer
measurement. An available committed journal with unusual accounting is distinct
from incomplete-journal F1. Offline restarted workers demonstrate reconciliation/
intervention, not actual new live planning continuation; provider spies establish
context forwarding, not performance.
Recorded recovery-assessment requests use `context-audit.jsonl` when readable
and valid, then fall back to `provider-requests.jsonl`. Both describe request
modes, not completed assessment or live performance. Missing/invalid evidence
in both archives stays unavailable; it is not a zero count.

## Privacy and evidence references

Configure `privacy.literals` for case-insensitive literal removal in every JSON,
JSONL and HTML value/key, including structured reasons, labels and paths.
`suppress_fields` removes values by case-insensitive field name throughout the
derived structure; defaults include goal, password, secret, API key, credential,
image bytes and private target snapshots. `suppress_paths` uses **campaign-relative,
case-sensitive** glob patterns, separately for each selected campaign. For a
source directory `runs/paired-offline-control` relative to `--root`, use
`row-0000/*` to suppress its first row's emitted evidence paths, links and read
receipts. `runs/paired-offline-control/row-0000/*` and `ROW-0000/*` do not match
that row. The example report specification includes the matching `row-0000/*`
rule; remove it if those private metadata paths should be visible.

Path suppression affects emitted evidence/reference/receipt metadata, not source
reads or metric collection. Suppressed reads retain private internal hashes for
immutability checks; an emitted anonymous receipt is explicitly suppressed with
no filename or digest. Their immutable contents may still contribute metrics and
provenance. Configure literal or field rules for sensitive content, including
campaign diagnostics; a path glob does not redact arbitrary text or row IDs.
Suppression and literal redaction happen before serialization or
HTML escaping. Keys that redact to the same label remain distinct. The report
records configuration hashes/counts, never the literal rule values. Keep the
private specification separately for regeneration. These are configured controls,
not automatic secret detection, screenshot OCR or a publication approval.

No raw PNG, database, log or executable HTML is embedded/copied. Private evidence
links are disabled by default. Opt-in `private_evidence_links` permits only
validated existing local JSON/JSONL links inside the selected source root; raw
data behind them remains private and is not redacted by the reporter. Sensitive
or suppressed paths lose both path and link. Missing, blocked, suppressed and
private-available evidence are distinct. Absolute/traversal/URL paths, symlink
aliases and nonregular files are rejected; bounded reads use directory handles
and `O_NOFOLLOW`. This is a private local tool, not a hostile same-user sandbox
or a guarantee that files cannot change after report generation.

CLI specifications may live outside `--root`, including ordinary private paths
with spaces or Unicode names. Admission walks every component without following
symlinks, accepts only regular files up to 1 MiB, and performs a bounded,
nonblocking read. Duplicate keys (also nested), nonfinite JSON numbers and strict
schema violations return the generic sanitized failure before report generation.
FIFOs, directories, symlinks and oversized specifications are rejected without
reading their contents or creating output.

Symlinked parents are rejected by design. On this development macOS host, `/tmp`
and `/var` are aliases for `/private/tmp` and `/private/var`; use canonical paths
such as `/private/tmp/report-spec.json`, or repository-relative paths such as
`examples/offline-report.json`. These host aliases are not universal across OSes.

HTML escapes untrusted content, has no scripts or external resources, and uses
a restrictive CSP. Desktop/mobile output is checked in the pinned offline,
sandboxed browser. No reports or raw artifacts are uploaded to GitHub/Linear.
Only source changes and ordinary draft-PR metadata belong to the authorized
private repository workflow. Parent owns separate external review-comment
authorization; this reporting workflow does not bypass it.

Retain successes, failures, original diagnostics and report sources through parent
review under D6 manual review **2026-10-23**. No automatic deletion, publication,
license/provider/account/credential selection, paid spending or real-disk work
is introduced. Missing evidence and inherited correctness holds remain explicit.
