# Software evidence and RM10 readiness

**HOLD — 2026-10-23.** The offline software evidence supports continued software
work, not a hardware purchase or a claim that M1–M4 are complete. The real-model
pilot and two held-out recovery examples are missing, and correctness/dependency
gates remain held. No RM10, spare target or disposable disk has been inventoried.

This is the bounded documentation deliverable for PRO-328.
Its dependencies remain PRO-317 (Done) and PRO-327 (In Review, offline delta
accepted only). Parent owns full-issue acceptance and review decisions. The
[purchase gate](project-plan.md#hardware-purchase-gate), [decision ledger](pending-decisions.md)
and [accepted architecture](decisions/README.md) retain their original scope.

## Frozen evidence and criterion mapping

Software measurements below belong to exact commit
`f9b27d23cbda085589d9496b91558f57011cb11e`, whose PR #13 base is
`8838554163151d15b932e2594b3c36a61cb233fb`. This documentation does not redate or
rerun those campaigns. The local evidence links resolve in the retained private
checkout; ignored artifacts are not uploaded with this document.

| Frozen evidence | Result and limit | Retained authority |
| --- | --- | --- |
| Parent checks at `f9b27d2` | 1,203 tests passed once, pytest-reported 240.54s; Ruff, formatting of 151 files and mypy on 131 source files passed; three smokes/eight task paths passed. Deterministic invariants, not live-model or device value. | [Parent acceptance](../artifacts/reviews/pro-327-f9b27d2/parent-acceptance.json), [check receipts](../artifacts/reviews/pro-327-f9b27d2/parent-checks/results.json) |
| PR CI at `f9b27d2` onto `8838554` | Run 40028948524/job 120672083836: 24 steps and 1,203 tests passed, 426.70s. Actual checkout test-merge `63d9c5509e761e986a3bf3c06eba70c7a3e65c78`. No merged-main CI for this held stack. | [CI audit](../artifacts/reviews/pro-327-f9b27d2/parent-ci-audit.json), [GitHub run](https://github.com/TitanicToddler/collider-kvm/actions/runs/40028948524) |
| Final independent reporting review at `f9b27d2` | Round 3 of 3 accepts the offline delta only. Astra and Opus each executed 63 focused cases, including three native browser cases; these subsets/repetitions add no unique tests or rollouts. | [Final triage](../artifacts/reviews/pro-327-f9b27d2/round-3/parent-triage.md), [Astra execution audit](../artifacts/reviews/pro-327-f9b27d2/round-3/astra-execution-audit/audit.json), [Opus execution audit](../artifacts/reviews/pro-327-f9b27d2/round-3/opus-execution-audit/audit.json) |

The following preserves all six original criteria; “met” is limited to the stated
evidence or planning record and does not override an unmet dependency.

| Original PRO-328 criterion | Status as of this record | Evidence and outstanding work |
| --- | --- | --- |
| Contract, crash-recovery, input-cleanup, and stale-observation tests pass. | **Met for frozen offline software.** | The full parent/CI suites above include [backend contracts](../tests/test_backend_contract.py), [journal crashes](../tests/test_journal_crashes.py), [input lifecycle](../tests/test_input_lifecycle.py) and [recovery viewport checks](../tests/test_recovery_viewport.py). This does not waive F1 or establish device behavior. |
| Retain a real-model held-out recovery example for controller restart and one for transport outage, including unsuccessful attempts in the report. | **Unmet.** | Both real-model examples are explicitly missing. The negative held-out mock below is not a substitute. D3/D4 and actual provider activation/compatibility precede execution. |
| Review the paired pilot, costs, failure modes, and remaining unknowns; do not invent a target success rate. | **Partial.** | Archived controls and missing pilot reviewed below; actual 40-rollout real-model pilot, billing and performance evidence remain unavailable. No target success rate is selected. |
| Record required spare target/disposable disk, HDMI/USB/power arrangements, firmware/API questions, and optional ATX accessory needs. | **Met as a requirements/questions record.** | The hardware table below records prerequisites and unknowns; no inventory, compatibility or availability is established. |
| State a go/hold decision and remaining blockers. This issue does not authorize purchasing hardware. | **Met: HOLD.** | Blockers and prerequisite sequence below; no purchase authorization. |
| M1-M4 can be finished with no RM10. | **Met as the planning boundary.** | [M1–M4](project-plan.md#milestones-and-exit-gates) require no RM10 in principle. Their outstanding real-model and correctness gates still prevent completion here. M5–M6 require actual hardware. |

## What the archived controls establish

The existing [parent report](../artifacts/reviews/pro-327-f9b27d2/parent-archive-probes/report-a/report.html),
[JSON](../artifacts/reviews/pro-327-f9b27d2/parent-archive-probes/report-a/report.json)
and [source specification](../artifacts/reviews/pro-327-f9b27d2/parent-archive-probes/report-spec.json)
retain four **separate** cohorts. Their original attempts, unsuccessful outcomes,
raw reasons and grading gaps remain in private source archives.

| Cohort / original private directory | Source slots / independently graded | Raw outcomes |
| --- | --- | --- |
| Parent PRO-326 control — `artifacts/reviews/pro-326-8838554/parent-paired-example` | 40 / 39 | 0 success, 24 failure, 15 intervention, 1 incomplete |
| Writer PRO-326 control — `artifacts/reviews/pro-326-implementation/paired-frozen` | 40 / 40 | 0 success, 24 failure, 16 intervention |
| Parent held-out console negative mock — `artifacts/reviews/pro-327-e87ca3d/parent-heldout-example` | 1 / 1 | 1 failure; simulator evidence only |
| Inherited F1 diagnostic — `artifacts/reviews/pro-326-implementation/upstream-F1-diagnostic/uncommitted-cancel` | 2 / 0 | 2 incomplete slots: one affected execution and one unstarted slot |

There are 83 source slots plus 40 separately tagged unperformed live placeholders:
123 JSONL records, not 123 executed rollouts. The planned live pilot has 20 pairs,
zero started/graded slots and unavailable success count/rate. Shared-seed mock
controls, writer/parent repeats and CI runs are not independent live samples.
No inferential/Wilson interval, generalization or improvement estimate follows.
Safe pauses, interventions and incomplete outcomes are distinct from independently
graded task success; an ACK or model claim alone does not establish completion.

| Cohort | Available resource rows | Cumulative actions / steps | Accounted mock calls / synthetic tokens | Accounted source wall seconds |
| --- | --- | --- | --- | --- |
| Parent 40-slot control | 40 / 40 | 104 / 104 | 149 / 149 | 477.92056226730347; includes the anomaly below |
| Writer 40-slot control | 40 / 40 | 104 / 104 | 152 / 152 | 16.25960946083069 |
| Parent held-out mock | 1 / 1 | 0 / 1 | 1 / 1 | 0.10010290145874023 |
| F1 auxiliary | 0 / 2 | Unavailable | Unavailable | Unavailable, not zero |

These are conservative cumulative row-level collections, not sums of earlier
attempt snapshots or refunded charges after interruption. Available fake cost
counters are zero accounted micro-USD; actual billed cost, observed provider
tokens, completed recovery assessments, actual human approvals and confirmed
consequential repeats are unavailable. Observation-to-ACK spans include inference
and dispatch in the source host-wall domain; they are not transport-only or
monotonic latency. See [metric provenance and limits](reports.md#metrics-and-their-limits).

The parent row-0024 remains raw `incomplete / independent_grade_unavailable`
with an **available committed journal**, original creation/accounting, two
attempts, two action/call/token charges, one unresolved input and zero restarted
sends. Restart wall accounting is 449.72345995903015s against a 12s cap; final
collection is 449.79141092300415s. Historical whole-command 63.73 monotonic seconds
is supplied context, not a new measurement. Cause is **unknown**; do not filter,
normalize or attribute it to sleep/clock changes. It is distinct from F1's
incomplete journals. [Retained anomaly/F1 evidence](../artifacts/reviews/pro-327-f9b27d2/parent-archive-probes/retained-anomaly-and-F1.json)
and the [immutability audit](../artifacts/reviews/pro-327-f9b27d2/parent-acceptance.json)
retain 1,757 unchanged parent files / 61,560,066 bytes. The writer's 61,556,041
bytes differ by 4,025 only because another held-out fixture was selected.

Failures remain evidence. The older `e87ca3d` parent run had 1,170 passes and one
unchanged `Page.reload(5000ms)` timeout; its later exact-case/full-suite passes do
not erase the unknown-cause failure. Astra's older `60b9cfb` run remains 58 passes,
three Chromium startup failures and exit 1, cause unknown. Current V1 is resolved
by final Astra's **own** successful native execution at `f9b27d2`, not borrowed
parent/Opus coverage. [Final triage](../artifacts/reviews/pro-327-f9b27d2/round-3/parent-triage.json)
and [writer evidence audit](../artifacts/reviews/pro-327-f9b27d2/parent-writer-evidence-audit.json)
preserve the original reports, failed attempts, denials and metadata limitations.

## Missing real-model evidence

| Required held-out example | Current evidence | What must eventually be retained |
| --- | --- | --- |
| Controller-process restart | **Missing real-model example.** Offline reconciliation and a held-out negative mock do not establish live continuation. | Frozen held-out task/layout, model/parameters and source/lock identity; actual controller interruption and resumed worker identity; screenshot/HID-only observations/actions, cumulative charges, independent private grade, interventions and final outcome. |
| Transport outage | **Missing real-model example.** Simulated fault controls do not establish real-model or RM10 transport performance. | Frozen task/fault procedure and connection generations; before/after-effect uncertainty, reconnect/liveness and input cleanup evidence; resumed decisions, cumulative resources, independent grade and final outcome. |

Retain unsuccessful, aborted, incomplete and ungraded attempts alongside any
successful example and all requested pilot slots. Preserve uncertain effects;
reconcile before unsafe repetition and never claim exactly-once target effects.
The model sees screenshots/HID task data only; private grading, fixture state and
fault controls stay outside its input. Trusted host approval remains separate
from model output or screen instructions. [Contracts](contracts-v1.md),
[input control](input-control.md) and [recovery](recovery.md) define these limits.

Before any such run, D3 requires a human-selected provider/model/account and
credential handling plus actual connection/activation/compatibility work. D4
requires the approved currency/spend cap, exact matrix/model, elapsed-time limit
and stop conditions. Authorized coding/review-model sessions do not authorize
application spending. No run, credential discovery or replacement mock demo is
part of this readiness record.

## Hardware prerequisites and verification questions

The accepted initial assumption is a **powered-on target**. Every item below is
unverified; no ownership, availability, firmware, connectivity or capability is
inferred from a simulator or upstream project. These are questions for the later
authorized device stage, not results of PRO-329 discovery.

| Area | Required operator choice or later verification | Current state |
| --- | --- | --- |
| Spare target and disposable disk | Select the exact spare target and disk; identify all attached storage and acceptable data-loss boundary. Trusted per-operation erasure approval must bind target/disk/operation and be renewed if identity changes or is uncertain after interruption. | Neither inventoried; no safe disk identity or erasure approval. |
| Video / HDMI | Establish the target's actual video output, connector/adapters, cable and RM10 capture arrangement; later verify native/preview geometry, resolution transitions and coordinate transforms. | Arrangement and compatibility unknown. |
| USB HID / control | Establish target/device USB ports, cabling and HID path; later verify supported keys/buttons, press/release/hold behavior, serialization, reconnect cleanup and uncertain late effects. | Cabling and semantics unknown; no input sent. |
| Media / Linux boot path | Determine whether virtual media is supported at all and what attach/eject/boot path is usable. Otherwise select and verify an alternative Linux boot-media workflow before installation; later pin/checksum the chosen image. | Virtual media and Linux boot-media path unverified; no download, install or unattended provisioning claim. |
| Network / intended local Wi-Fi | Select the actual local network topology and intended Wi-Fi path, access/authentication and outage procedure; later measure actual connectivity and reconnect limits. | No network or device connectivity inventoried. |
| Power | Confirm device supply/cable requirements separately from target power. Begin with target already on; determine behavior through disconnect/restart without assuming remote power control. | Device and target power arrangements unknown. |
| Firmware / API / authentication | Record actual model/firmware, authentication/session expiry, transport endpoints and error semantics. Verify snapshot provenance/liveness, geometry/generation changes and HID semantics on the actual device. Do not assume PiKVM parity. | No device/API access or compatibility verification. |
| Optional ATX accessory | Decide whether later tasks need on/off/reset and whether a compatible accessory/target header exists; discover and test exact support before advertising it. | Need and compatibility unknown; accessory not assumed. |

Unsupported or unverified media/power operations must remain typed unavailable
under the [v1 contract](contracts-v1.md#proposals-actions-and-acknowledgements).
The original adapter boundary and separate license/reuse decision remain in
[ADR 0003](decisions/0003-upstream-and-adapter-boundary.md); operational approval
and private evidence limits remain in [ADR 0004](decisions/0004-scope-and-private-evidence.md).
This checklist contains no vendor capability assertion requiring a substitute
for actual device verification.

## Decision and prerequisite sequence

**HOLD.** The following frozen draft stack remains unmerged; offline acceptance
does not grant predecessor acceptance or a repair/review exception.

| Held authority | Frozen head | Outstanding gate |
| --- | --- | --- |
| [PRO-324 / PR #10](../artifacts/orchestration/2026-10-22-day/held/pro-324.json) | `af22f78b0811d629cb5736c148aa2a45348aa454` | D3/D4 actual provider connection, activation, compatibility and application spending decisions. |
| [PRO-325 / PR #11](../artifacts/orchestration/2026-10-22-day/held/pro-325.json) | `8ae304664ab8422de2357198be46dc1d5cf4a70b` | Unresolved P3 F1: empty/uncommitted startup-journal final collection can overwrite cancellation or promote a deadline to campaign error. Three reviews exhausted; no repair/fourth review authorized here. |
| [PRO-326 / PR #12](../artifacts/orchestration/2026-10-22-day/held/pro-326.json) | `8838554163151d15b932e2594b3c36a61cb233fb` | Offline delta accepted only; actual paired pilot and inherited dependencies held. |
| [PRO-327 / PR #13](../artifacts/orchestration/2026-10-22-day/held/pro-327.json) | `f9b27d23cbda085589d9496b91558f57011cb11e` | Final offline delta accepted only; inherited gates and actual real-model held-out evidence missing. Three reviews exhausted; no further repair/review authorized here. |

1. Resolve D3/D4 and the held correctness/dependency gates under appropriate
   human authority; retain current failures and unchanged acceptance criteria.
2. With approved provider access and bounded spending/time/stop conditions,
   collect the missing real-model held-out examples and paired pilot. Retain all
   attempts and actual cost/coverage evidence, then reassess the software gate.
3. Only after that reassessment consider D5 hardware/target/disk/media decisions.
   Purchasing remains a separate human decision; a goal or this record grants
   no disk-erasure approval.
4. Stop before [PRO-329](backlog.md#m5--rm10-adapter-and-linux-provisioning): its
   actual [boundary receipt](../artifacts/reviews/pro-327-f9b27d2/round-3/pro329-boundary-observed.json)
   requires the actual GL-RM10 and a disposable target even for initial read-only
   capability discovery. No device access, provisioning or hardware experiment
   is authorized by this documentation task.

D1 license/source reuse and D2 publication remain separate decisions. Keep raw
traces, screenshots, journals, credentials and unsuccessful attempts private;
only concise metadata and local paths belong here. D6's **2026-10-23 manual
review date means retain through review**, not automatic deletion. This record
grants no new retention, publication or raw-upload permission.
