# Durable local journal and bounded steps

PRO-321 adds an original standard-library SQLite journal and a real one-step
runtime integration. It persists intent before backend input, retains dispatch
and budget evidence through process death, and excludes competing local owners.
The [PRO-322 recovery integration](recovery.md) adds separate immutable
dispositions and operational readiness without rewriting original dispatch
evidence, restoring a target or granting approval.

## Composition and privacy

`collider_kvm.journal.Journal` owns one database per run. Supply the trusted run
and target IDs, task version, and `manifest.agent_task()` projection. Resume
requires exact equality of that projection, version, identities and image policy;
changing a goal, allow-list or budget cannot silently start a different run in
the same file. Full evaluator manifests, fault schedules and oracle answers are
not needed by the executor or sent to a policy.

```python
from pathlib import Path

from collider_kvm.control import OperatorContext
from collider_kvm.journal import Journal
from collider_kvm.journal.models import Resources
from collider_kvm.runtime.durable import DurableExecutor

# Inside the evaluator's async context, after the host classifies this synthetic phase:
operator = OperatorContext(
    target_id=(await backend.status()).target_id,
    phase="synthetic fixture",
    resource="disposable simulator",
    nondestructive=True,
)
with Journal(
    Path("runs/example.sqlite"),
    run_id="example-run",
    target_id=(await backend.status()).target_id,
    task_version=manifest.task_version,
    task=manifest.agent_task(),
    retain_images=False,
) as journal:
    step = await DurableExecutor(journal, backend, operator=operator).step(
        model=model,
        action_id="step-1",
        model_bound=Resources(),  # Explicitly offline, no external provider spend.
    )
```

For approval-required phases, keep this same journal open and continue the live
`ApprovalRequired.prepared` handle after trusted review, as shown in
[input control](input-control.md#host-authority-and-stopping). Continuation uses
the existing reservation/proposal/observation with no second model call or charge.
Elapsed time includes approval waiting. Recalling `step` is a new preparation;
its action/reservation ID remains single-use. The handle is process-local and
becomes invalid when its original journal owner closes.

Immediately before target claim, durable continuation uses `preflight_action`
under that owner and operation lock to reject already-known action eligibility
or cumulative-budget failures. It persists elapsed time without changing prior
charges, and adds no rejected action intent or target marker. `begin_action`
still rechecks authoritatively **after** target claim. A later limit crossing,
crash or ambiguous persistence failure can therefore still leave conservative
target quarantine; this is no cross-database transaction or marker-cleanup rule.

The policy still receives only `AgentTask` and the current public `Observation`.
Journal handles, filesystem paths, checkpoints, resource settlement, fixture
controls and grades stay private. Checkpoint progress is descriptive JSON; it
cannot authorize input, resolve uncertainty, assert success or grant approval.
This is an architectural boundary, not an OS sandbox against arbitrary imports.

`DurableExecutor` first records a fresh observation, commits a conservative model
reservation, obtains/validates the proposal, then commits intent, action charge,
checkpoint and event together **before** calling `Backend.send`. It uses the same
acknowledgement correlation and uncertainty logic as `execute_step`. The ACK
commits before follow-up capture. Failed follow-up capture leaves the original
action/ACK intact and raises `ObservationError` carrying both. A failed ACK commit
raises `DispatchPersistenceError` carrying the received evidence; the durable
intent remains unresolved. Caller cancellation propagates with durable generic
uncertainty when the database can still commit. A disk failure cannot promise
that its final diagnostic was persisted.

Every action ID and model reservation ID is single-use; a known duplicate raises
`JournalError` without another charge, policy call or dispatch. An unacknowledged
intent or an uncertain ACK blocks another durable step in the same run/database,
including one with a different ID, until an activated recovery resolution exists.
`pending()` retains original uncertain evidence; `unresolved()` is the operational
gate. Reopening retains it without replay or invented acknowledgement. A recorded
accepted/applied ACK is input evidence, never an independent task verdict.
Explicit new observation remains possible within the elapsed-time budget, but
does not resolve the pending action. Use the [bounded recovery path](recovery.md).

Intent commits before send and cannot certify that send was reached. For example,
expiry immediately after intent can leave a generic uncertain ACK with zero input;
clock rollback can prevent even that ACK commit and leave only pending intent.
These conservative records grant no replay permission or proof of non-application.

## Transactions and versions

The database uses explicit `BEGIN IMMEDIATE` / commit / rollback, foreign keys,
zero SQLite busy timeout, rollback-journal `DELETE` mode and `synchronous=EXTRA`.
Initialization verifies the selected settings rather than silently falling back.
New database files use mode 0600. State, metadata-only observations, immutable
action intent/ACK, model reservations, and revisioned transition events occupy
separate tables. Each state transition and its cumulative usage/checkpoint/event
commit in one local transaction. Checkpoint updates require the expected revision
and cannot clear pending intent or reset usage.

An external SQLite read transaction held open during a live executor can block a
writer's commit, even when that reader uses `mode=ro`. With `DELETE` mode and zero
busy timeout, an ACK commit can then fail promptly with a SQLite lock error;
`DispatchPersistenceError` retains the received ACK while intent remains pending.
Prefer inspecting after the executor's journal closes, or release any live read
transaction promptly. The fail-fast settings and dispatch uncertainty are retained.

SQLite's [atomic commit](https://sqlite.org/atomiccommit.html) and
[synchronous settings](https://sqlite.org/pragma.html#pragma_synchronous) depend on
the local filesystem correctly implementing locking and flushes. The tests kill
actual processes; they do not simulate power cuts or certify storage hardware.
Transactions cannot include the external target effect. Identical pending intent
can therefore accompany an unchanged target or an already applied action.

`PRAGMA application_id` identifies this journal; `user_version=3` identifies the
schema. Private records remain strict `record_version=1` plus public contract
v1.0. Empty databases initialize to v3. Original v1 databases add `recovery_state`,
`resolutions`, `job` and `commands`; v2 databases add only `job` and `commands`.
Each migration and validation runs in one transaction. Original rows remain
intact; SIGKILL rolls back new tables/version. [Job accounting](agent-control.md#budgets-and-schema)
adds lifetime loop/command limits without inventing old loop history.
A nonempty unversioned database, foreign application ID, unknown schema or
incompatible record is rejected. There is no destructive migration, implicit
downgrade or task upgrade. Open validates SQLite integrity, foreign keys, durable
accounting, checkpoint/action consistency and recovery event/activation evidence.
All validation remains inside the initialization/migration transaction, so a
rejected corrupt v1 open leaves its original version, tables and rows untouched.
Active resolutions require exact committed target proofs, including on ordinary
durable preparation/dispatch. Continuation charges and ACK completion are
correlated transactionally; see [recovery state and limits](recovery.md#limits-backoff-and-continuation).

## Cumulative accounting

Action attempts are charged at committed intent, including a later backend
validation rejection. They are never refunded after a timeout, cancellation or
restart. The runtime checks remaining action capacity before requesting a model
proposal and checks again when committing intent.

Elapsed time includes downtime: a persisted creation wall time defines the run
duration, with nondecreasing sampled wall time and elapsed usage stored at each
transition. Nonfinite/negative clocks and clock rollback fail closed. Forward
clock jumps can exhaust a run. Reads of current usage also persist its time floor;
reopen, disconnect and reconnect do not reset it. The runtime bounds observation,
model and send waits by remaining duration; action timeout also applies to send.
These are cooperative cancellation limits, not guaranteed return deadlines or
rollback of native commands.

Trusted callers supply a `Resources` upper bound before an external provider call:
model calls, tokens, and integer micro-US dollars. The task's USD cap is rounded
down to that unit; provider estimates/actual charges must be rounded up by their
trusted adapter. Zero resources explicitly mean an offline policy. A nonzero
resource estimate must include a call. The [Responses wire adapter](agent-control.md#responses-wire-adapter-and-live-boundary)
settles synthetic usage in tests; actual live transport/account/billing remains
pending D3/D4. No paid provider or benchmark is invoked by the offline paths.

`reserve_model` atomically charges the bound before the call. Unknown outcomes
retain the entire reservation across crashes. `settle_model` records known actual
usage exactly once; charges remain the component-wise maximum of reserved and
known usage. Even known lower usage does not refund capacity in this conservative
v1 policy. Known overruns are recorded truthfully and block later external calls;
they are not discarded because they exceed the limit. The existing model protocol
does not return provider usage, so nonzero runtime reservations remain unresolved
until a trusted caller explicitly settles them. Offline zero reservations can
settle immediately. Budget records do not constitute spending authorization.

## Local ownership

Both runtime entry points acquire the same nonblocking POSIX
[`flock`](https://docs.python.org/3.12/library/fcntl.html#fcntl.flock) exclusion for
run and target. The durable journal additionally owns its resolved database path.
The fixed same-user host registry is `/tmp/collider-kvm-owners-<uid>` (resolved on
macOS), mode 0700; hashes name stable lock inodes. Changing database directory,
working directory or TMPDIR does not create a separate target/run lock domain.
Lock files are never unlinked; their contents/PIDs are not ownership evidence.
Kernel-held descriptors release on actual owner death and are close-on-exec.
Forked or cross-thread use of a journal handle is rejected.

All durable executor objects sharing a journal also share its operation lock;
concurrent operations are rejected. Closing an active journal is rejected until
its local I/O wait and cancellation cleanup finish. The older ephemeral helper
also owns run/target exclusion before observing, planning and dispatching, so it
cannot bypass a durable owner. It does not gain persistence or cumulative budgets.

[PRO-323 input control](input-control.md) adds a separate persistent target ledger
before controlled input. An unresolved marker blocks both runtime paths across
new runs/databases and owner death, including death after an ACK commit but before
native-settlement completion. Trusted explicit resolution records a disposition;
it leaves the original journal intent/ACK/budgets intact. Old journals in arbitrary
locations require target bootstrap review; opening a fresh DB never proves safety.

The guarantee remains cooperating-process, same-OS-user, single-host local storage.
Other users/hosts, registry deletion, programs ignoring these APIs and hostile
arbitrary Python are outside it. There is no distributed device lease.

## Images and evidence gaps

Image retention is **off by default**. Metadata always retains the original
observation ID, geometry, timestamps, provenance/liveness and opaque image ref;
PNG bytes never enter SQLite. Opting into `retain_images=True` writes validated
PNGs under `<database>.images/`, keyed by SHA-256. File bytes are flushed and
atomically renamed, then directories flushed, before metadata can commit.

A crash can leave unreferenced content files or `.pending-*` temporary files.
There is no automatic deletion; preserve them for manual evidence review. A
metadata commit failure rolls back its observation/checkpoint/event while any
already published image remains an orphan. Missing, omitted or corrupt files
raise explicit `ArtifactUnavailable`; no image, current reference, liveness
assertion or grade is fabricated. `load_observation` returns historical evidence,
never a fresh backend reference. A durable step always observes again.

These controls are not a recorder/redactor for secrets. Use only synthetic
fixture captures in this campaign, keep credentials outside metadata/checkpoints,
and retain raw success/failure logs privately in ignored `runs/` or `artifacts/`.
The campaign's manual retention review is 2026-10-23 under
[D6](pending-decisions.md). No external upload or automatic deletion is added.

## Crash validation and limits

`tests/test_journal_crashes.py` runs a guard-first child that owns the real durable
executor and scripted policy. The parent keeps the actual Chromium driver,
browser/context/page and private counter oracle alive. SIGKILL tests cover:

- Committed intent before dispatch: target unchanged, intent pending.
- Target effect before reply: counter changes once, intent pending.
- Child ACK receipt before journal commit: ACK was received, intent still pending.
- Committed ACK before follow-up capture: original ACK survives reopen.
- Checkpoint update inside an actual uncommitted SQLite transaction: prior state,
  event count and usage survive rollback.
- Resource reservation inside a transaction versus after commit: no partial
  charges, and committed unknown reservations never refund on restart.
- Schema initialization and cross-process run/target exclusion/reacquisition.

An independent SQLite reader checks committed intent before the parent sends
native input. Exact private target effects are checked separately from public
uncertainty and durable metadata. Tests exercise real termination and reopened
databases, not only raised exceptions or recreated target snapshots.

Run the normal locked/offline full checks plus
`uv run --locked --offline pytest tests/test_journal.py tests/test_journal_crashes.py`.
All standalone subprocess entry prefixes enable the Python socket guard before
application imports and verify blocked IPv4/IPv6. No hardware or paid model is
needed. The [input lifecycle tests](input-control.md#evidence-and-compatibility) additionally
verify native settlement and cross-run quarantine. Journaling still does not
resolve target outcomes, authorize replay or replace independent grading.
[Recovery tests and the restart demo](recovery.md) add fresh observation,
dispositions and persistent limits. Live providers and the evaluation runner
remain later milestones.
