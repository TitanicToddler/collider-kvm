# Offline cold-restart comparison

PRO-326 adds a model-context baseline and a frozen paired software control above
**held** draft PRO-325/PR #11 at `8ae304664ab8422de2357198be46dc1d5cf4a70b`.
PRO-325 was not accepted: three review rounds are exhausted and P3 F1 remains.
During empty/uncommitted journal startup, final collection can overwrite an
established active cancellation or promote an actual budget deadline to campaign
infrastructure error. Original false journal provenance is fixed; F1 is not.
This work leaves collection, classification and aggregation unchanged. Raw
affected classifications remain retained and cannot prove correct interruption
accounting. Correcting/re-reviewing F1 requires separate human review-boundary
authorization; this work is not a fourth review or further remediation.

PRO-324/PR #10 also remains In Review at
`af22f78b0811d629cb5736c148aa2a45348aa454`: actual live-provider connection,
activation and compatibility remain UNFULFILLED under D3/D4. Criteria and
dependencies are unchanged. The stack is not accepted, dependency-complete,
main-ready, purchase-ready or Done. Parent owns acceptance and issue reviews.

## Reproduce the mock control

After the pinned setup, use a fresh directory:

```sh
uv run --locked --offline python scripts/offline_paired_evaluation.py examples/offline-paired-evaluation.json --output artifacts/my-paired-control
uv run --locked --offline pytest tests/test_paired_evaluation.py
```

This is **40 offline software-control slots / 20 pairs**, not a completed
budgeted live pilot, held-out vision trial, billing test or performance claim.
The `visible-button` mock reacts to public PNG pixels: click the center of blue
primary-button pixels, otherwise declare unverified completion. It cannot read
named choices, understand goals, infer interrupted effects or verify success.
Development-console colors are explicit policy assumptions. No task/seed/action
table, DOM, fault/fixture state, grader or hidden action oracle enters the model.
Image negatives and independent false-completion tests cover these limits.
Named-choice failures are retained. Public demonstration scripts are separate
positive controls, not independent vision evidence.

## Context and safety

Both variants use the same model/configuration, public goal/allow-list, PNG and
geometry contract, resource bounds, timeout, operator scope, approval rules,
recovery policy, step/command limits and restart allowance. Fresh fixture and
provider processes reset between rollouts. Only model-visible progress differs:

| State | `cold-v1` | `durable-v1` |
| --- | --- | --- |
| Public goal/current screenshot | Same public surfaces | Same public surfaces |
| Agent progress before this process | Empty | Restored public action count and up to four operation/ACK summaries |
| New actions in this process | Retained while alive | Retained and persisted |
| Private oracle/fault/fixture state | Unavailable | Unavailable |
| Host journal/start/ACK/intent/reservations | Retained, host-only | Retained, host-only |
| Quarantine, native ownership, scoped approval, charges | Enforced | Enforced |

`ContextProvider` removes the historical prefix **before invoking the model**.
It captures the host action count at process entry; after relaunch the baseline
receives no old operation, including the pending intent. Its own new uncertain
actions remain visible. A regressed host count fails closed. The underlying
model fingerprint and bounds match; the lifetime host binding additionally pins
strategy, preventing silent strategy switching on reopen. Private
`context-audit.jsonl` binds PID/epoch, host/exposed counts and model/task/image
hashes. Audit fields never enter the public provider request.

Both use the original `JobService`, `DurableExecutor` and bounded reconciler.
The baseline journal is retained host safety/accounting, not restored agent
memory. A real matching owner SIGKILL or interrupted runtime causes an actual
new process against the same target/run/journal for either strategy. Neither
erases markers/ACKs, resets time/steps/spending, grants approval or recovery
permission, or blindly replays input. The mock's unknown recovery assessment
retains the existing operator/exhaustion gates. Forgetting cannot bypass them.

## Frozen matrix

Four development tasks at seed **7**: persist-setting, setup-wizard, boot-entry,
synthetic-install. Each has the following five conditions and two strategies:

| Condition | Exact trigger |
| --- | --- |
| clean | No event |
| controller crash | Kill owner after application of input 2, before ACK |
| post-effect disconnect | Disconnect after application of input 2, before ACK |
| stale video | Reuse earlier native frame before observation 2 |
| resolution change | Before observation 3, native 640×480 / preview 320×240 |

4×5×2 = **40 slots / 20 pairs**. The inherited deterministic order is cold then
durable per pair; it is fixed, not randomized, and supports no improvement claim.
Logical triggers and one restart opportunity match. Unreached faults remain
explicitly pending. Video/geometry alone authorize no restart: existing matching
crash/interrupted-runtime admission remains authoritative. Actual delivery,
process exits and conservative stops are retained rather than fabricated.

The example uses max 4 actions, 4 steps, 8 synthetic model calls/tokens, zero
synthetic cost, 12 seconds total per rollout and 300 seconds per campaign.
Downtime counts; restart never reissues budgets. Pair IDs are inherited unchanged;
additional `pair_design_id` hashes the full shared task/model/fault/seed/budget/
step/restart/campaign configuration, excluding row/strategy identity. Manifest,
source/lock/model/task/fault versions and public traces remain provenance.

`report.json` is the unchanged raw upstream report. `pairing.json` references
every requested clean/fault slot, including failures, pauses, interventions,
missing and aborted work; it copies raw dispositions/counts and explicitly
carries F1. No filtering, normalization or ignored denominator is introduced.
`paired-artifacts.json` hashes all retained files, including original reports.
This is pairing/provenance plumbing, not PRO-327 reporting or PRO-328 readiness.

After pilot review, planned seeds **7, 8, 9, 10, 11** give **200 slots / 100 pairs**.
This is a plan only: executable control rejects five-seed inputs; expansion does
not launch automatically. A live pilot also requires D3/D4 selection, approved
spend/time bounds and resolved correctness/dependency gates. No improvement is
presumed. The parent wrapper and actual children prove IPv4/IPv6 denial before
application imports; native runs are sequential and Chromium sandbox stays on.
Live requests remain denied before targets, even with budgets. No credentials,
hardware, real disks, provisioning, publication or license change is introduced.
Raw successes/failures stay private/ignored through parent review under D6 manual
review **2026-10-23**; no automatic deletion or raw upload.

| Unchanged criterion | Independent evidence / held work |
| --- | --- |
| Same model/goals/observations/policy/approvals/budgets | Shared model/public request, unchanged host safety, context-only projection and cumulative controls |
| Relaunch both; cold versus restored progress | Actual process-death/disconnect PID/context tests, retained intent/ACK/quarantine/no-refund; startup interruption accounting held by F1 |
| Four tasks × five conditions | Frozen manifest and exact timings above |
| One seed / 40 slots; define 200 expansion | Reproducible offline control and review-contingent five-seed plan; budgeted live pilot unperformed |
| Record clean results/all failures; no presumed improvement | Full raw report, pairing/denominators, stop/denial/false-completion controls; F1 correctness and PRO-327 analysis remain held |
