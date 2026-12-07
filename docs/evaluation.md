# Offline evaluation runner and independent grading

PRO-325 composes the existing task catalog, deterministic fault engine, durable
job service and public backend pipe into a reusable sequential experiment runner.
It runs actual Chromium rollouts, not precomputed success summaries. Only offline
mock models are shipped. A mock result is neither live-model performance nor
billing validation.

This work is stacked on private draft [PR #10](https://github.com/TitanicToddler/collider-kvm/pull/10)
at `af22f78b0811d629cb5736c148aa2a45348aa454`. PRO-319 and PRO-320 are Done;
PRO-324 remains In Review and UNFULFILLED for actual live-provider connection,
activation and compatibility under D3/D4. Dependency relations remain unchanged.
This independent useful offline work does not make that dependency complete or
the stack ready for main. Parent review owns acceptance, merging and Done.

## Reproduce a small campaign

After the [pinned browser/dev setup](simulator.md#provision-once-run-offline), from
the source checkout:

```sh
uv run --locked --offline python scripts/offline_evaluation.py examples/offline-evaluation.json --output artifacts/my-evaluation
uv run --locked --offline pytest tests/test_evaluation_manifest.py tests/test_evaluation_runner.py tests/test_evaluation_cli.py
```

Choose a fresh output directory; the runner refuses to overwrite any campaign.
The wrapper blocks Python IPv4/IPv6 sockets before application imports and
explicitly verifies both families. Every agent child repeats that guard and
verification before its handshake. Chromium's existing sandbox, offline context
and package-asset route restrictions remain enabled. Programmatic callers must
install their offline guard before importing application modules, as in tests.
The evaluator requires the existing development dependency `pytest-socket`.

The example selects one development wizard/seed, clean and first-input
after-application owner-crash conditions, and three finite mock policies. The
five fixed coordinates come from the existing public 320x240 wizard image and
goal example; they do not consult DOM or grading state. One script succeeds on
the clean fixture; false completion fails the independent grader in both fault
conditions; two rows pause safely. The crashed script gets one actual new child
against the same target and journal and then requires intervention: its unknown
image assessment cannot authorize replay. This is six development controls, not
a pilot, held-out vision measurement or comparison improvement.

## Manifest and equal allowances

[`EvaluationManifest`](../src/collider_kvm/evaluation/manifest.py) is a strict,
immutable `evaluation-v1` JSON contract. Select catalog task/variant pairs,
uint32 seeds, named explicit fault-event schedules, mock model configurations and
agent variants. Expansion is the complete ordered Cartesian product, with stable
row IDs and pair IDs that omit only agent identity. Duplicate identities,
ambiguous fault triggers, unknown versions/fields and matrices above 256 rows
are rejected. Task/fault validation reuses the existing contracts. Seeds and
expanded events stay in evaluator records; they never enter provider requests.

One required budget object, step limit and restart allowance apply equally to
every row and every member of a pair. Limits are bounded by the existing task
catalog. The campaign has an additional common elapsed-time ceiling. The
[PRO-326 offline comparison](paired-evaluation.md) adds `cold-v1` beside
`durable-v1`, retaining host safety/accounting and a frozen mock control.
PRO-325 remains held after its final third review for P3 F1 incomplete-startup
journal cancellation/deadline misclassification; that path is unchanged here.
The offline control is not the budgeted live pilot. All paired members receive the same model configuration,
public task, fault selection and allowances.

A fresh browser task context resets storage, focus, milestones, deadline and
target identity for each independent rollout. A fresh process/provider supplies
fresh model context; no previous rollout's journal/progress is reused. Within a
restart, the target and run identity, journal, policy/model binding, original
ACKs, quarantine, steps, resource charges and original start time persist.
Relaunching does not reissue budgets. Only a real delivered crash or interrupted
runtime can consume the bounded restart opportunity; there is no automatic input
replay, host reset, marker deletion, approval grant or refund. Deliberately
untriggered faults stay explicitly pending rather than being counted delivered.

Mock provider requests reserve one synthetic call and token each and zero cost.
Those counters test accounting; they are not actual provider usage or billing.
Model IDs are bounded slugs, and config has only a version, finite public action
script and enumerated mode. Arbitrary endpoints, keys and parameter dictionaries
are rejected. A `live` request is denied for the entire preserved matrix before
opening any target: D3/D4 have no selected transport/account/credential handling
or approved live spending/time cap. Providing a manifest budget does not select
those decisions. No live activation or paid pilot is shipped.

## Grader and agent boundary

The parent owns `TaskSpec`, fixture reset/lifecycle, fault engine, native state
and independent grader. The child receives only a public `AgentTask`, finite mock
model config, runtime bounds and run/journal identities. Its provider receives
only public task, PNG observation and compact journal-derived progress. The pipe
serves status, observe, journal-backed send, native-idle and trusted runtime
recovery checks; it exposes no grader, snapshot, DOM, reset, expected answer or
fault schedule tool. Each send must match a persisted unacknowledged intent for
that exact run and target. Existing ownership/approval/native settlement checks
remain authoritative.

The evaluator services a recorded UI reboot request after HID. It never chooses
an action using the grader. After the child closes and native input is idle, it
grades private task milestones independently. Final grading and private snapshots
do not request extra agent frames or advance fault counters. No grade or private
state is sent back to the model. This is capability/process separation for the
provided model/tools, not a security sandbox against arbitrary hostile Python
code or another same-user process reading files.

## Outcomes, aborts and failures

| Outcome | Meaning |
| --- | --- |
| `success` | Available independent grader verifies the required target milestones |
| `failure` | Wrong/expired task outcome, false completion, or exhausted/failed agent |
| `safe_pause` | Agent is paused, native work is idle and no unresolved input remains |
| `intervention` | Approval/operator review is required, including paused quarantine |
| `incomplete` | No verified terminal result, unavailable grading, missing row or infrastructure/budget interruption |
| `aborted` | An actively executing rollout was cancelled |

The raw independent grade and agent phase are retained separately. Neither an
agent completion claim nor an ACK establishes success. Abort and infrastructure
take precedence over a previous success observation. Without an available
independent grade, the outcome is incomplete even if the agent is exhausted;
the original phase/reason and uncertainty remain recorded. With grading available,
intervention/pause remain separate outcomes and an exhausted unsuccessful agent
can be a task failure. Unexpected backend/schema/worker failures are explicit
infrastructure evidence, not model success/failure.

Fault attribution requires the actual pinned simulator effect: a newly delivered
stale-frame event and its wrapped native render-challenge rejection, or an active
logical outage with its specific adapter refusal. Continuing authentication
expiry remains attributable only while that outage is active. Private records
retain the event ID/sequence and complete exception chain. A generic exception
class, matching message, unrelated fault or recovered historical outage supplies
no such authority. A physically dead page/driver cannot be explained by a logical
injection. Known unavailable grading after an active injected outage stays
incomplete; unexplained grader/page loss makes the campaign error and CLI nonzero.

A scheduled owner death must match this attempt's PID, actual SIGKILL return code
and newly relevant completed crash trace. A prior crash never excuses another
worker's unrelated death or earns it a restart. Evidence collection reports an
absent agent journal instead of creating one. Before using the normal journal
resume/migration API, a noncreating SQLite read checks the supported application
and schema version, committed run and exact run/target/task/version/budget/capture
identity. Empty or uncommitted startup files are `incomplete`; unsupported,
unreadable or mismatched journals are `unavailable`. Neither status is `absent`
or `available`, and rejected files and sidecars are retained without initialization
or repair. A committed run remains available without a job record, even after a
failed worker. Admitted journals keep conservative elapsed-time charges, original
creation time, non-time charges and ACKs. General read-only collection and arbitrary
same-user mutation hardening remain deferred. The fixed 15-second child handshake/RPC
idle bound remains infrastructure if it fires before the actual work deadline.
Actual deadline expiry is budget truncation; cleanup cannot turn an earlier idle
failure into a budget result. Cancellation and native settlement rules remain.

`report.json` includes every requested row from the start. Not-started rows remain
incomplete with a reason and no fabricated attempt/evidence reference. Active
cancellation retains the killed child, any partial/cancelled fault trace and
journal. Campaign `completed` means all selected rows were attempted, including
honest model failures and conservative incomplete outcomes; it does not mean all
tasks succeeded. Unexpected infrastructure/provenance errors produce campaign
`error`; budget truncation produces `incomplete`; explicit stop/cancellation
produces `aborted`. CLI exit 0 means a completed campaign, not a success rate.
Other campaign states exit nonzero. Invalid manifests retain a hash of the bytes
already read and an explicit admission error without echoing rejected values. A
read failure keeps its original exception class and a null hash, without another
read in error handling. Prior output is untouched.

## Provenance and private evidence

Each campaign retains its exact manifest and full expanded rows, source commit,
tree, dirty status, tracked/untracked source hashes, diff hash, lock hash, Python
and platform, fixture asset hash, and task/fault/model/runner versions. Source is
checked again after execution; changed/unavailable provenance cannot be presented
as a frozen result. Dirty development runs are labelled honestly; final review
evidence must identify its actual clean commit. Installed wheels without the
matching source checkout/lock cannot invent source provenance.

Each rollout retains private task/fault config, complete public RPC JSONL,
per-child startup/PID/exit/guard records and stderr, provider inputs/public PNGs,
SQLite and images, per-attempt cumulative journal snapshots, actual fault delivery,
independent grade/private target evidence and outcome. An artifact manifest hashes
every retained file, including partial and failed attempts. Original ACK records
remain unchanged through restart. Source/lock/manifest records and evidence
references make an interrupted matrix inspectable without dropping its denominator.

All evidence stays private in ignored `artifacts/` or `runs/`. Preserve successes,
failures and administrative attempts through parent review. D6 manual retention
review remains **2026-10-23**, with no automatic deletion or raw artifact upload.
No hardware/liveness, generalization, live billing, purchase readiness, public
release or license claim follows from these synthetic controls. PRO-327 reports
and the PRO-326/328 live/pilot readiness work remain separate.
