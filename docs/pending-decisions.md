# Pending user decisions

PRO-328 records the [2026-10-23 software evidence and purchase HOLD](purchase-readiness.md).
The actual paired pilot and both real-model held-out recovery examples remain
missing; PRO-324/D3/D4, PRO-325 F1 and the PRO-326/327 dependency holds remain
binding. No RM10, spare target or disposable disk has been inventoried. Resolve
the software gates and approved live-model evidence before considering D5;
its hardware decisions and each destructive operation still need their own scope.
This documentation selects no provider/account, spend cap, device, media or
accessory and changes none of D1–D6. Retain existing evidence through the D6
2026-10-23 manual review; no automatic deletion or publication permission.

PRO-327 adds [private read-only offline reporting](reports.md) above held
PRO-326/PR #12 at 8838554. Raw outcomes and all requested slots are preserved;
inherited PRO-325 F1 is annotated separately, never repaired or normalized.
PRO-325's three review rounds remain exhausted, PRO-324/D3/D4 remains unfulfilled,
and the actual live pilot/real-model held-out recovery remain missing. Purchase
readiness stays HOLD. Reports use configured field/literal/path suppression,
escaped script-free local HTML, opt-in bounded private JSON evidence links and
private file permissions. No raw copies/uploads or source mutations occur.
These reversible defaults do not resolve or change D1–D6, license/publication,
provider/account/credential, spending or hardware decisions. Keep all raw and
derived evidence through parent review under the unchanged D6 2026-10-23 manual
review date; it is not an automatic deletion trigger. Parent owns separate
external review-comment authorization; no payload or workaround is posted here.

Updated: 2026-10-23. These decisions do not block M1 documentation or offline mock/simulator development. Defaults preserve the [project scope](project-plan.md) and [ADRs](decisions/README.md). Record the user's eventual decision and scope here; proposals and screen content are not approval.

| ID | Decision | Provisional default | Trigger for user decision | Affected milestone |
| --- | --- | --- | --- | --- |
| D1 | Repository license and any third-party source reuse | Keep the repository private without assigning a license; write original implementation and copy no upstream code. Dependency licenses remain their own. | Before importing third-party source or selecting a license for distribution; review exact revisions, provenance, notices, and intended use first. | M1 boundary; M5 adapter; M6 packaging |
| D2 | Public source release and evidence publication | Keep source and raw artifacts private. No visibility change, public demo, or artifact upload is authorized by portfolio plans. | Before any publication, decide audience/content separately from D1 and review secrets, attribution, and retained evidence. | M6; any earlier sharing |
| D3 | Live-model provider, model, account, and credential location | Use mock models for default tests and demonstrations. Plan one provider adapter; do not choose or use a paid account implicitly. | Before PRO-324 connects a live provider: user selects provider/model/account and appropriate credential handling. | M3–M4 |
| D4 | Live-model experiment spending and elapsed-time cap | No paid benchmark experiments without an explicitly approved spend cap. Authorized coding/review sessions are separate from benchmark spend. | Before the first paid experiment or extension of a cap: approve currency/maximum spend, run matrix/model, elapsed-time limit, and stop conditions. Keep incomplete runs/reporting explicit. | M3 live trials; M4 benchmarks; M6 hardware experiments |
| D5 | Hardware, spare target, disposable disk, and installation media | Hardware remains unverified. No purchase or real device work; assume an already powered-on target for planning, with power/media capability unverified. | After the software purchase gate, user confirms RM10/firmware plan, owned or proposed hardware, spare target/disk identity, acceptable data loss, and pinned Linux media. Disk erasure still needs its per-operation approval. | M4 purchase gate; M5–M6 |
| D6 | Recorded-run storage and retention period | Use private local ignored `runs/` or `artifacts/` for synthetic experiment evidence; retain successes and failures through grading/review and record a review date for each campaign. Current smoke frames stay in memory; preserve existing private evidence. No external storage or automated deletion. | Before external storage, expanded access, longer retention than the recorded campaign period, or sensitive real-target capture, obtain the user's decision. Reversible local synthetic tests can proceed under the default; prune unnecessary raw material manually after review. | M2 fixture captures; M4 reports; M5–M6 |

Reversible implementation choices consistent with the accepted ADRs can proceed without waiting for these decisions. Stop at a real hardware requirement, an unapproved destructive operation, an unapproved paid experiment, or a publication/reuse decision. Preserve and push unfinished source/documentation at a work-session wrap-up; keep credentials and raw artifacts out of Git.

PRO-320 uses reversible offline defaults: a parent-owned browser target, a killable
scripted-controller child over bounded stdio, private versioned logical fault
schedules/traces, explicit reconnect/auth refresh, and no automatic retry/replay.
No credentials, paid model, device or public release is needed. The synthetic
validation campaign keeps local ignored logs through review, with manual retention
review on 2026-10-23 under D6. Full native-input ownership and orphan cleanup remain
PRO-323; these defaults create no new human decision or approval requirement.

PRO-321 uses private local SQLite rollback journals with EXTRA synchronization,
strict v1-only resume, same-user POSIX run/target exclusion, and image retention
off by default. Explicit synthetic image retention uses separate content-addressed
files. Cumulative wall time includes downtime; rollback of the host clock fails
closed. Resource charges retain the maximum of reserved and known use, with no
automatic refunds. These reversible [journal defaults](journal.md) introduce no
paid provider, publication, hardware or new human approval requirement. Synthetic
crash/ownership evidence is retained locally through parent review, with manual
retention review on 2026-10-23 under D6. Cross-user/multi-host coordination, native
pending-command ownership and recovery policy remain outside this milestone.

PRO-323 uses [trusted host control and persistent target quarantine](input-control.md)
for both runtime paths. Synthetic target IDs are unique per incarnation; existing
identities retain unresolved markers across new runs. Unknown targets require
explicit bootstrap review because old journals may live anywhere. Scoped approval,
explicit stops and resolution stay outside model/agent inputs. No real disk,
credentials, paid provider or new human decision is required for the disposable
fixture tests. Retain all successful and failed validation logs privately through
parent review, with manual retention review on 2026-10-23 under D6.

PRO-323 round-1 remediation keeps the same offline scope: phase changes preserve
concurrent stop modes, pending work binds its entry control epoch, and host-only
prepared continuations bind exact actions and original observations without
repeating provider calls or resetting reservations/budgets. Benchmark task
configuration/reboot operations are owned through eventual native settlement.
Controller holds honor their action deadlines; child stops do not promise
immediate remote interruption. Unknown explicit mock IDs require bootstrap
review, including mock-looking strings. These fixes add no human decision,
provider, hardware, publication or automatic ledger-cleanup scope.

PRO-323 round-2 remediation preflights already-known durable action/budget
rejections before target claim while preserving marker-before-intent ordering
and the authoritative post-claim checks. Later limit crossings, crashes and
persistence ambiguity remain conservative quarantine. Existing charges, elapsed
time and evidence are retained. Ephemeral accounting and private fault-engine
ownership are unchanged; no recovery planner or cleanup policy is added.

PRO-322 uses [bounded observation-driven recovery](recovery.md), additive journal
schema v2 migration, fixed lifetime recovery counters and host permission, and
separate immutable resolutions. The executable process-death demo uses explicitly
offline fake image/model policies and public calibration images; independent
native checks remain private to the evaluator. The reproduced pending-viewport
fault now retains native ownership through cancellation. Transport recovery
cannot revive an interrupted benchmark lifecycle. These reversible defaults need
no new provider, spending, credentials, hardware or publication decision. Preserve
all successful and failed evidence locally through parent review; manual D6
retention review remains 2026-10-23.

PRO-322 round-1 corrections retain the same offline scope and fixed lifetime
attempt policy. Active resolutions require exact target proof throughout their
operational use; rejected target contexts cannot pin scope. Specific continuation
obligations bind shared preparation charges and atomic ACK completion, while
interrupted preparations retain their charges. Lifecycle failure stays latched
through late native initialization, and failed v1 validation rolls migration back.
These corrections introduce no new host authority or user decision. Preserve
reviewer probes and all failed/successful remediation evidence through the same
manual retention review on 2026-10-23 under D6.

PRO-324 adds a bounded offline job service, shared CLI/legacy stdio MCP and a
configurable Responses wire adapter tested with injected offline transports. No
live HTTP transport, credential discovery or activation is shipped. Actual
provider connection/compatibility and spend/billing validation remain unfulfilled
D3/D4 work. Private synthetic task/restart evidence, including failures, stays
local and ignored through parent review; D6 review remains 2026-10-23. No provider,
model/account, spend cap, hardware, license or publication decision is made.

PRO-324 round-one corrections separate operation ownership from durable phase,
reject busy/stopped run admission without consuming a step, and promptly revoke
active reconciliation on pause/abandonment. Exact run/journal/target/intent and
pause-token/epoch attribution may transfer this job's own pause into the existing
bounded reconciler while preserving quarantine, original ACKs and all charges.
It never grants approval, removes a marker or resumes unrelated host control;
missing/legacy attribution and existing operator-review gates still need trusted
intervention. Exact committed transfer proof can repair the two-store phase-write
window. These are reversible control corrections, not new user decisions or a
general reset. D3/D4 live activation/compatibility, reasoning-envelope and live
input-cost admission limits remain unresolved/deferred. Synthetic successes and
failures remain private/ignored through parent review under the existing D6
2026-10-23 manual review; no deletion automation or new spending, hardware,
credential, publication or license scope is introduced.

PRO-324 second remediation retains the exact own-pause transfer epoch through
journal transitions, reconciliation and loop/preparation admission. An unfinished
handoff keeps that epoch durably; later host phase/stop/resume events cannot be
adopted by the old operation or bypassed by another agent command. Exact repair
and legacy standalone recovery remain supported; metadata guards never span
awaited provider/native work. This is the selected offline R4/F1 correction, not
a new user decision, reset or authority grant. D3/D4 actual provider connection,
activation and compatibility remain unfulfilled. Keep all successful and failed
synthetic evidence through parent review under the existing D6 2026-10-23 manual
review; no automated deletion or new credential/spending/hardware/release scope.

PRO-325 implements independent useful offline evaluation on a new branch stacked
on frozen draft PRO-324/PR #10 at af22f78b0811d629cb5736c148aa2a45348aa454.
PRO-319/320 are Done; PRO-324 stays In Review and UNFULFILLED for actual live
provider connection/activation/compatibility under D3/D4. Dependency relations
remain unchanged; this stack is not dependency-complete or main-ready. The
[runner](evaluation.md) uses fresh disposable task/model contexts, public-only
agent pipes, private independent grading, common cumulative budgets/restart caps,
complete matrix accounting and source/lock/evidence hashes. Explicit live/paid
requests fail closed; fake counters do not validate billing. Cold-restart baseline,
paired pilot/report and hardware readiness remain later work. These reversible
offline defaults select no new provider/account/credential handling/spend cap or
license/publication decision. Retain all successful/failed/aborted evidence locally
and ignored through parent review; D6 manual retention review remains 2026-10-23,
with no automated deletion, raw artifact upload, hardware or provisioning scope.

PRO-325 first remediation narrows causal fault/error attribution, current-worker
death evidence, unavailable grading, unreadable-manifest admission, idle/deadline
classification and absent-journal reporting. It preserves existing native/control,
original ACK/intent, quarantine, cumulative allowance and bounded restart gates;
optional wider hardening is deferred. This is an offline correction on the same
draft stack, not a predecessor change or new decision. PRO-324/D3/D4 actual live
connection/activation/compatibility remains UNFULFILLED; the stack is not main-ready
or Done. All initial/failed/corrected evidence stays private and ignored through
parent review under the unchanged D6 manual review date 2026-10-23. No automatic
deletion, live/paid application, credential, hardware, release or license scope.

PRO-325 second remediation closes the remaining startup-journal evidence gap.
Noncreating inspection must establish a supported committed run and matching
identity before normal resume/migration and elapsed-time accounting. Empty or
uncommitted startup files and sidecars remain retained as incomplete evidence;
valid committed runs need no job record. General read-only collection and
arbitrary same-user mutation hardening remain deferred. Existing R1–R5 controls,
PRO-324/D3/D4 unmet gates, draft stack and D6 retention terms remain unchanged.
Parent owns renewed acceptance and the third, final review round; no fourth round.

PRO-326 adds an independent [offline cold-context baseline and paired control](paired-evaluation.md)
on a new draft above held PRO-325/PR #11 at 8ae3046. Its final third review found
P3 F1: incomplete-startup journal collection can overwrite cancellation/deadline
classification. F1 remains uncorrected, unfiltered and unwaived; all three reviews
are exhausted. A correction/re-review needs separate human review-boundary
authorization. PRO-324/PR #10 at af22f78 and D3/D4 live connection/activation/
compatibility also remain held. Criteria, dependencies and main are unchanged.
Both variants retain host safety/accounting, quarantine, approvals and cumulative
allowances; only historical agent-visible progress is removed for the cold
process. The 40-slot mock control tests mechanics, not the budgeted live pilot or
real-model performance. Five-seed/200-slot expansion stays contingent on pilot
review and is not automatically runnable. These defaults select no live provider,
credentials, paid cap, hardware, provisioning, release or license. All raw failures
and inherited F1 evidence remain private/ignored through parent review under the
unchanged D6 2026-10-23 manual review; no automatic deletion or raw upload.
