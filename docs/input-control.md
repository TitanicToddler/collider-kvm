# Input ownership and trusted host control

PRO-323 supplies a shared gate for `execute_step` and `DurableExecutor.step`.
Callers must supply an `OperatorContext` for the exact target. Only `AgentTask`
and the public image observation enter the model. Operator context, grants,
target ledger, native tasks and fixture controls stay with the trusted host.
The [bounded job service](agent-control.md) composes these gates with recovery,
offline planning and CLI/legacy MCP controls. It adds no OCR or human
authentication; live-provider activation remains pending.

## Host authority and stopping

The host declares a phase and resource identity independently of screen/task/model
text. Unknown/destructive phases require `operator.approve(prepared_action,
geometry=current_geometry)`. A grant binds target, run/action IDs, connection
generation, the complete action including its original observation ID, geometry,
trusted phase/resource and control
epoch; it is consumed once. A host-classified nondestructive phase permits low
risk operations within the task allow-list. Model `risk="low"`, expected
postconditions, fake approval fields and visible instructions grant no authority.
Consequential proposals require approval even in a nondestructive phase. Approval
never transfers to a newly observed frame or another proposal.

The host can call `prepare_step(...)` (or `DurableExecutor.prepare_step(...)`) to
obtain a `PreparedStep`, inspect `before` and `action`, approve that exact scope,
and call `await prepared.continue_step()`. The convenience `execute_step` and
`DurableExecutor.step` raise `ApprovalRequired` with that same live handle in
`request.prepared` when approval is missing:

```python
try:
    result = await executor.step(model=model, action_id="step-1", model_bound=bound)
except ApprovalRequired as request:
    assert request.prepared is not None
    with request.prepared as prepared:
        # Trusted host review of prepared.before.image_png and prepared.action.
        operator.approve(prepared.action, geometry=prepared.before.geometry)
        result = await prepared.continue_step()
```

Continuation calls no model/provider and captures no replacement before image.
It redeems the original immutable action/frame once. The adapter still validates
the current observation reference, generation and geometry immediately before
input: superseding the frame or reconnecting/resizing causes rejection, rather
than silent approval transfer. This binds evidence, not frozen GUI pixels; a live
target may change visually without a new observation.

An ephemeral preparation retains its run/target lease while awaiting host review;
explicitly close it when abandoned (the context manager does this). A durable
preparation requires the original journal owner to stay open. Its existing model
reservation/charge and elapsed-time budget remain in place; continuation neither
duplicates nor refunds them and commits intent only after authorization. A closed
journal invalidates its handle. Preparations are process-local, with no serialized
approval authority or crash-resume mechanism. [Recovery](recovery.md) obtains new
evidence and new approvals when needed. Retrying
`step` with the same ID is not continuation and still rejects duplicate IDs.

`pause()`, `cancel()` and `takeover()` persist a stop plus a new control epoch.
They block subsequent claims, invalidate old grants and interrupt a live step
through a cooperative monitor. The monitor checks explicit host state every
20 ms when the event loop/storage can run; it never checks input age. `resume()`
is a trusted host method, invalidates grants and does **not** clear quarantine
or a journal's pending action. Agent-facing resume instead checks exact
persisted agent-pause provenance or invokes existing bounded reconciliation; it
never exposes unconditional host resume. Phase/resource changes atomically increment the epoch without changing
the current stop mode. Every preparation retains its entry epoch and rechecks it
synchronously before authorization and claim. A cancel/resume or phase change
between monitor polls cannot revive an old pending proposal or approval handle;
only a new step can enter at the new epoch.

The atomic target claim is the dispatch boundary. A stop after claim can interrupt
the current command but cannot undo input already submitted. Cleanup attempts
releases, including release input which may itself finish a click. No rollback,
exactly-once effect or replay guarantee follows. Python code which can import
private APIs is trusted; this library is not an OS sandbox or proof of human
identity. A future trusted operator transport must preserve this separation.

## Native ownership and held input

The simulator serializes native input, lifecycle changes and observation. Keys
and modifiers use explicit down/up steps. The adapter records a conservative
held entry **before** issuing down, removes it only after an up acknowledgement,
and attempts every remaining release in `finally`. A lost primary key-up is
compensated there. Cleanup failure preserves held uncertainty and the original
exception (with a cleanup note); every release is attempted even if another fails.
All three mouse buttons, pointer moves, wheel input and release-all share ownership.
Reconnect attempts all supported key/modifier/button releases before enabling input.

`KeyPress.hold_seconds` defaults to zero, remains a complete chord, must be shorter
than its action timeout and must fit `Capabilities.max_key_hold_seconds` (default
zero). The simulator advertises up to 299 seconds. A declared hold ends at its
own duration, its own cancellation/deadline, or explicit operator interruption
when the runtime directly owns the adapter. In the test-only child-controller
path the parent owns native input: stopping the child prevents further claims,
but an already-submitted hold can continue until its duration/action deadline.
IPC cancellation drains its correlated reply within the original action deadline
plus bounded native-cleanup and transport allowance; it does not promise immediate
remote interruption. The parent honors the full action deadline, rather than
applying the ordinary 10-second RPC limit to a longer permitted hold.
There is no stale-input watchdog which can shorten unrelated legitimate holds.

Native tasks are shielded from caller cancellation, retained strongly and have
their results/exceptions collected. An interrupted send waits up to the cleanup
budget for the issued command and releases. If work remains, the session stays
disconnected and observation/reconnect/reset fail closed until settlement. Even
after settlement/reconnect, the runtime's persistent uncertain marker remains.
The native command may finish late; a newly painted frame alone is insufficient.

Startup and page replacement own their whole native acquisition/initialization.
A late `new_page()` result after interruption is closed. Interrupted replacement
leaves the seam disconnected; `SimulatorHarness.recover()` explicitly closes
pages and waits for owned work, followed by a requested reset and reconnect.
Another reset cannot race unresolved creation. Browser/driver teardown is owned
and bounded by one cleanup deadline; unresolved work remains tracked, rather than
being canceled and mislabeled settled. Benchmark `open_task` configuration,
reset configuration, private snapshots/grades and reboot verification also use
bounded owned lifecycle operations. A canceled configuration may complete later;
it remains pending and not input-idle meanwhile. A successful late reset commits
its matching episode metadata while keeping the public target disconnected.
Native renderer failure exceptions are
retrieved after channel closure. A noncooperative transport can still prevent
settlement; closing a Python task alone supplies no completion proof.

Geometry remains observation-bound: resize invalidates references, commits the
new native dimensions only after the native viewport operation, and new preview
coordinates are transformed from the next observation. Reconnect increments the
generation. Old references/generations are rejected before input.

## Persistent target quarantine

Each opaque target identity has a version-1 SQLite ledger beside the fixed
same-user local ownership registry (`/tmp/collider-kvm-owners-<uid>`, resolved on
macOS). Files stay under the private 0700 directory; SQLite uses rollback journal
and EXTRA synchronization. Paths do not depend on cwd, run DB or TMPDIR. Events
append intent, provenance, ACK evidence, control changes and explicit resolutions.

Before claiming a target, durable continuation preflights the journal's existing
action-ID, pending-action, run/task identity, allow-list and cumulative-limit
checks under its original journal owner and operation lock. Elapsed approval wait
is persisted; no charge is reset or refunded. Already-known ineligibility rejects
without a new target marker, run intent or input. No await or ownership gap
separates this preflight from claim and the authoritative `begin_action` recheck.

The target marker commits **before** the durable run's intent transaction and
before possible input. These are separate databases: a crash between commits can
conservatively quarantine input which never happened. A limit crossing after
preflight's clock read or a persistence failure after claim can also retain that marker:
preflight reserves nothing and provides no cross-database atomicity. Failures
after claim never trigger a generic catch-and-clear. Only known ACK evidence
**after its run commit**, plus the trusted adapter's native-settled/no-held-input
attestation, permits normal marker completion. Generic adapters without that
private attestation remain quarantined. Unknown ACKs, cancellation, failed ACK
commits and death leave the marker. An ACK commit followed immediately by death
can therefore still require review. Normal lease release, reconnect, a new frame,
new run/database or new ephemeral executor never removes it.

Resolution requires a trusted host context, paused target, exact inspected marker,
recorded operator evidence/reason, no live executor owner, matching target, and
an adapter attestation that native work/held input has settled. Call
`await operator.resolve(backend, expected_token=token, reason=...)`, then explicitly
resume. This records a disposition and permits a new run; it does not rewrite an
old intent/ACK, refund budgets, prove the target outcome, or authorize replay.
The old durable run's pending action still requires separate run reconciliation;
this generic target-only disposition does not activate it.

[PRO-322 recovery](recovery.md) integrates a second, owner-held resolution path.
It inspects the exact marker even when run intent is absent or an ACK is known,
commits a separate journal disposition before target settlement, and activates
it only after the matching target-ledger proof. Automatic resolution requires
fixed host permission for a nondestructive phase and nonconsequential operation.
Other outcomes require a single-use host review bound to current image, original
owner, recovery revision and control epoch. The model cannot call that review or
supply permission. Original actions/ACKs remain intact; target/observation/native
guards and normal input approval still apply to any new plan.
Every active disposition is checked against its exact committed target proof at
open and before durable authority is used. Every awaited assessment rechecks
current evidence/control, including no-marker paths. Retry obligations are charged
once in the common preparation path, so composing `reconcile` with ordinary
`step`/`prepare_step` preserves the same limit as the helper.

An unknown target starts paused with a bootstrap marker. Old v1 run databases in
arbitrary directories cannot be globally discovered, so migration requires the
same explicit trusted review/resolution. A fresh synthetic mock target/browser
session receives a unique incarnation ID and may bootstrap cleanly. For mocks,
only omitting the target-ID override uses the newly allocated incarnation; any
unknown explicit ID, including one beginning with `mock:`, requires review. Constructing
another wrapper with an existing identity never clears existing evidence. Future
physical adapters must use a stable device identity across reconnect/processes,
and cannot claim fresh synthetic provenance. Deleting the registry, OS cleanup
of `/tmp`, other users/hosts, hostile Python or bypassing the runtime are outside
this same-user single-host guarantee. Do not remove unresolved registry evidence.

## Evidence and compatibility

`tests/test_input_lifecycle.py` uses actual sandboxed Chromium for long holds,
lost key-up ACK, mid-chord failure, three buttons, reconnect releases, scroll
cancellation, operator interruption in both runtimes, late page creation,
unresolved renderer startup and malicious rendered instructions. Control tests
cover exact/reused/stale grants, explicit resolution and cross-run quarantine.
Review regressions add deterministic cross-context phase/stop interleavings,
entry-epoch changes before polling, actual request/approve/continue in both
runtimes with unchanged reservations, stale-frame and mismatched-grant rejection,
actual unresolved/delayed benchmark configuration in both variants, and an actual
controller hold lasting 12 seconds under a 15-second deadline.
The existing actual SIGKILL crash campaign now verifies that a fresh DB and an
ephemeral executor both remain blocked, including death after ACK commit.

The private v1 public models add optional hold/capability fields with zero
defaults; old stored complete-press intents retain their meaning. New serialized
records contain these fields and older strict readers reject them. No downgrade
or on-disk journal schema migration is attempted. The target ledger is separately
versioned. No hardware, paid model, source reuse or public evidence publication
is involved. Keep synthetic validation artifacts private through review; manual
retention review is 2026-10-23 under D6.
