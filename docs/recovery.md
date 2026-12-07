# Observation-driven reconciliation

PRO-322 adds bounded recovery to the original `DurableExecutor`. Reopen the same
`Journal` with its original task/version, run/target identity, budgets and image
policy, supply the same trusted host phase and recovery policy, and call
`reconcile` or `recover_and_continue`. The original checkpoint and pending input
are loaded before reconnect. No serialized approval or old observation becomes
a new dispatch grant.

## Evidence and dispositions

Every attempt reserves a durable attempt number before transport work. Recovery
then reconnects the same target, optionally refreshes simulated authentication,
requires an advanced connection generation, and obtains a current observation.
Target/generation/current geometry must agree with backend status. Native work
and held input must have settled, and the private adapter guard must attest that
the exact observation reference remains current. Unsupported adapters fail closed.

Freshness requires independently verified liveness, a host-clock capture during
the current read, bounded image age, and a previously unused source-frame ID.
Cached/stale frames, unknown liveness, old capture times and reused source IDs
cannot reach the assessor or resolve a marker. New IDs, receipt times, hashes and
changed pixels alone establish no liveness. The simulator verifies its painted
challenge; this is simulator evidence, not evidence about a physical video stream.
The ordinary mock remains `liveness=unknown` and cannot pass this recovery gate.

`RecoveryAssessor.assess(task=AgentTask, observation=Observation)` receives only
the public goal/constraints and image observation. It returns a strict
`RecoveryAssessment`: `satisfied`, `not_satisfied` or `unknown`, a bounded semantic
progress key, and a reason. Journal paths, original pending input, host permissions,
fault schedules, native state and independent grader answers stay outside that
interface. This package boundary does not sandbox arbitrary Python imports.

After the awaited assessment, every disposition rechecks exact control
mode/epoch/marker, current frame/native settlement and image age. This includes
clean no-marker completion and continuation after an activated resolution. An
obsolete image gets another bounded attempt; changed control remains gated.
Run/operator target identity is checked before persisting fixed recovery scope,
so a rejected unrelated context cannot pin the run to the wrong scope.

| Disposition | Required host conditions | Result |
| --- | --- | --- |
| `observed_completion` | Current image supports the postcondition; trusted nondestructive phase, nonconsequential original input, and explicit host policy allow this disposition | Record a separate resolution; preserve the original input/ACK |
| `safe_retry` | Current image says the goal remains unmet; trusted nondestructive phase, nonconsequential original input, and its exact operation is in the host's repeatable list | Resolve uncertainty operationally, then allow a bounded **new plan** |
| `operator_required` | Consequential/unclassified phase, ambiguous outcome, progress stall or missing required evidence | Keep input blocked and record a concrete reason |
| `exhausted` | Persistent attempt, retry or original run budget is exhausted | Persist a terminal stop; reopening cannot reset it |

`not_satisfied` is not proof that the original input never happened. Repeatability
is an explicit trusted host decision about that exact operation in that phase.
The default policy authorizes neither automatic completion nor repetition. Model
risk labels, visible instructions and checkpoint progress cannot supply host
authority. Even an apparently satisfied consequential action requires review.

`RecoveryResult.review`, when available, is a process-local trusted host handle.
After inspecting its image, the host may call
`await review.confirm(disposition="observed_completion", reason=...)` or
`disposition="safe_retry"`. Confirmation binds the original owner, recovery
revision, exact image/generation/geometry, target marker, phase/resource and control
epoch. It is single-use, rechecks age and native settlement, and expires on owner
closure or any superseding frame/control change. It belongs outside agent-facing
tools. Confirmation does not approve the next input: a consequential new proposal
still requires its own exact-action approval through normal `PreparedStep`.

## Durable ordering and restart repair

The target ledger can contain a claim even when run intent never committed, or
after an ACK committed but before normal marker completion. Recovery checks that
global marker as well as `Journal.unresolved()`, correlating its immutable Action,
run, target and resolved database path. A different run/database cannot adopt it.
A missing marker with unresolved run input pauses; it does not silently invent
cross-store proof. Generic operator target resolution alone does not activate an
old run's pending input.

Settlement follows this order under the original owner/operation lock:

1. Validate current image, native settlement, host scope and control epoch.
2. Commit an immutable journal `Resolution`, including the exact original Action,
   marker/provenance, assessment, new observation, authority and reason. Keep the
   recovery state `settling`, which blocks normal input.
3. Recheck the current reference and image age. Atomically append an exact
   resolution-ID/digest/marker proof in the target ledger and clear that marker.
4. Activate the matching journal resolution and mark recovery complete.

There is no transaction spanning both SQLite databases. Death before target
settlement retains quarantine and requires another fresh attempt. Death after
target settlement but before journal activation repairs only from the exact
committed proof, then still reconnects and observes again before continuing.
Conflicting/missing proof fails closed. A later new marker cannot be cleared by
an old decision. Original intent, ACK, action charge and checkpoint progress remain
unchanged, including an ACK that is absent or uncertain forever.

Exact proof validation also applies to **every active resolution** at journal
open, operational pending/readiness checks, normal preparation/dispatch, and
after assessment. Activation requires that proof too. A modified disposition,
missing proof, conflicting proof or duplicate proof fails before it can authorize
planning/input. Decision commit compares the expected recovery revision, phase,
marker and scope inside its local transaction. These are persistent consistency
checks, not isolation from arbitrary same-user Python or coordinated database edits.

`Journal.pending()` remains the original immutable dispatch-evidence view.
`Journal.unresolved()` excludes pending inputs with an activated resolution and
is the operational gate. A target claim resolved without an actions row still
consumes its original action ID. A disposition means the host accepts proceeding
under recorded evidence; it does not rewrite historical dispatch certainty,
promise exactly-once effects, roll back the target or independently grade success.

## Limits, backoff and continuation

`RecoveryPolicy` is fixed once configured, including host phase/resource scope.
Defaults are five total attempts, one total new-plan retry, two repeated semantic
progress keys before a stall, 0.1-second exponential backoff capped at two seconds,
five-second per-operation waits and maximum frame age, no auth refresh, and no
automatic resolution permission. Strict bounded fields cap host configuration.
Attempt/retry counts span every recovery invocation, token and process in the run.
Restart during a read keeps that attempt charged. Persisted wall-clock backoff
survives death; no unbounded retry loop exists even if progress keys keep changing.
No-marker checks made through `reconcile`, including clean restart checks, consume
the same lifetime attempt budget. Repairing a committed settlement does not exempt
the mandatory fresh read: if the final attempt was already spent, repair may
legitimately leave no unresolved input but still stop the run as exhausted.
There is no refund or automatic extension. A timeout while waiting for backoff is
recorded as `backoff_wait_timed_out`, before another attempt or read is issued.

Every wait is also bounded by the original run's remaining duration, which includes
downtime, backoff and authentication work. Clock rollback fails closed. Assessment
resources are reserved in the existing journal before each policy call; unknown
nonzero usage retains the full bound. Reconnect/auth refresh cannot reset actions,
time, model calls, tokens, cost or recovery counters. Nonzero reservations require
a trusted upper bound; provider usage integration remains PRO-324.

Activating `safe_retry` creates a particular **owed continuation**. The shared
durable preparation boundary charges it once, before observation/model/approval/
input, whether entered through `step`, `prepare_step` or `recover_and_continue`.
The helper uses `recovery-retry:N` and does not add a second charge. A zero retry
budget blocks the first owed preparation before planning or input. The new step
obtains a fresh image, proposal, Action and any required approval under the original
run limits; it never resends the old envelope.

Persisted continuation records distinguish owed, reserved, interrupted and
completed work and bind each charge to its exact new action ID. A reserved
preparation gates other steps. ACK and continuation completion commit together;
an activated resolution can also complete an uncertain continuation. Once that
particular work is complete, a later unmet goal on clean restart is ordinary work,
not another retry authorized by historical `safe_retry`.

Death after reservation/preparation **without a committed target claim** keeps
the charge. Fresh no-marker reconciliation marks that preparation interrupted;
another owed plan must obtain a **new** charge within the remaining retry budget.
With no capacity it stops. If the target claim committed before journal intent,
its surviving marker instead requires marker reconciliation. An activated
resolution can complete that charged reservation even though no actions row was
written. This is operational disposition, not proof that the input was applied.
An old process-local prepared handle cannot transfer to the new obligation.
Fresh satisfaction can fulfil an unreserved obligation without issuing input.
Reopen, durable readiness and fresh reconciliation validate the complete ordered
continuation chain against committed activation, charge, interruption and
completion events. Every interrupted record must retain its successor owed or
reserved plan or evidence-backed completion; a missing, duplicated or reordered
uncharged tail cannot become ordinary-work authority. ACK/resolution evidence
still validates charged completion. Missing or inconsistent history fails closed,
including pre-review v2 safe-retry records whose continuation history cannot be
established. Original evidence remains intact; no speculative backfill invents
whether a retry ran.
Exhaustion remains terminal. Pause/cancel/takeover preserve all charges and gates.

Operational resolved IDs come from each exact-proof-checked immutable resolution
Action, including claim-only resolutions. The nullable action-ID index column is
checked at open and cannot by itself hide a newer pending command on a live
journal. This consistency check does not claim arbitrary same-user database isolation.

SQLite schema v2 adds `recovery_state` and `resolutions` to the five v1 tables.
The additive v1 migration and version update are one initialization transaction;
SIGKILL inside it rolls back to v1. Existing rows/budgets/checkpoint progress do not
change. Failed accounting/reference/open validation also rolls back both the new
tables and version. Unsupported/foreign schemas fail closed. Open validates recovery counters
against events, decision/observation identity and activation consistency. Private
record version 1 and public contract v1.0 are unchanged.

## Executable evidence and limits

After normal offline provisioning, run:

```sh
uv run --locked --offline python scripts/offline_recovery_demo.py --output artifacts/recovery-demo --phase after_apply --crash target_commit
```

The wrapper enables the Python IPv4/IPv6 socket guard before application imports.
The parent owns the actual sandboxed Chromium target; genuinely separate children
own the durable executor. It SIGKILLs the initial child after backend completion
before ACK delivery, then optionally kills recovery after attempt reservation,
journal decision commit or target settlement. Restart retains that same target.
Use `--phase before_apply` for proven nonapplication in the **independent evaluator**;
the policy receives no such phase or proof. Reports retain PIDs, return codes,
original absent ACK, counters and separate private target checks. Both cases end
with one native pointer move and the original pending record intact.

This demonstration uses an explicitly **OFFLINE FAKE** template-image assessor
and pointer model. Calibration images come from public screenshots/HID on a
separate clean fixture. Cropped pixel equality supplies a deterministic semantic
assessment; it is not freshness evidence or a general vision model. The independent
oracle remains in the parent and never enters policy input. No live provider,
cold-restart comparison, pilot performance result, hardware or CLI/MCP product
interface is claimed.

Tests also cover repeated SIGKILLs exhausting all attempts, stale/reused frames,
auth failure/refresh, new geometry and replanning, native viewport cancellation,
control races, operator scope, migration rollback, corruption and cumulative
resource/retry limits. Raw successes and failures stay in private ignored paths,
with manual retention review on 2026-10-23 under [D6](pending-decisions.md).

Review regressions additionally cover actual SIGKILL after continuation
reservation, preparation, intent and ACK; altered/missing/conflicting active
proofs; every no-marker assessment outcome; rejected-context recovery; and actual
late page acquisition/configuration failures in both benchmark variants. A
failed lifecycle remains latched after late native settlement. Neither harness
reconnect nor effective availability can clear it. Only successful supported
explicit whole reinitialization (foundation harness reset) or episode replacement
releases that condition; a sub-operation finishing late cannot do so.
