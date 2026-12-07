# Deterministic simulator fault injection

PRO-320 adds an evaluator-owned fault layer around the existing actual Chromium
target. Public contracts remain v1.0. The planner receives only `AgentTask` and a
backend with `status`, `observe`, and `send`; schedules, hook phases, target state,
traces, controller supervision and grading stay private. This is the existing
architectural boundary, not an OS sandbox against arbitrary Python imports.

## Scheduling and evidence

`collider_kvm.simulator.faults` defines strict, immutable v1 `FaultEvent`,
`FaultSchedule`, `FaultTrace` and `FaultReport` records. Unknown fields, invalid
versions, non-uint32 seeds, invalid phase/kind combinations, conflicting triggers,
and unsupported dimensions are rejected. There is at most one event per matching
trigger; a phase cannot mix wildcard and operation-filtered counters.

`seeded_schedule(seed, kind=...)` selects a versioned transport/outage/latency or
controller-crash profile: bit 0 selects before/after dispatch, and the next bits
select the first, second or third validated dispatch boundary. Custom schedules
specify exact event ordinals, optional operation filters, geometry and bounded
latency. The expanded schedule and seed belong in the private run manifest/report.
`fault_manifest(episode, schedule)` supplies the existing opaque fault reference
and seed without changing the episode's canonical task specification or its
`agent_task()` projection.

Counters advance only on the specified logical boundary. Rejected actions do not
advance dispatch counters or consume faults; status and grading calls do not
advance any fault counter. Observation attempts count at `before_observe` after
availability/lock acquisition. Wall-clock delays do not choose triggers. No global
RNG or timer races select faults. Caller deadlines can still cancel an attempted
latency event; that actual cancellation is recorded rather than counted as delivery.

Each consumed trigger gets a private trace before cancellable metadata collection.
The trace records event ID/kind, actual phase/ordinal/operation/action ID, native
dispatch evidence, injection outcome and an optional validated-JSON target-state
snapshot. Controller events also record actual PID and exit status. Snapshot
failure/cancellation is explicit and cannot erase an already delivered fault.
`engine.report()` separates planned, attempted and completed counts, retained
traces and untriggered event IDs. An armed, failed or cancelled injection is not a
completed fault. Dispatch completion is HID evidence, not a task-success oracle.

## Supported faults

| Fault | Actual behavior and independent check |
| --- | --- |
| Transport failure | After validation/reference consumption, either omit native dispatch or finish it and discard its acknowledgement. Both return the same correlated `uncertain/unknown` transport error. Tests inspect counter 0 versus 1 privately and reject reference replay. |
| Disconnect / reconnect | The same before/after boundaries disconnect the logical transport while keeping the browser/page and target state alive. Only an explicit evaluator reconnect restores access, advances generation and requires a fresh observation. |
| Authentication expiry | A synthetic transport-session expiry, using no credentials. Reconnect requires explicit `refresh_auth=True`; no silent refresh, target reset or task-deadline refund occurs. Public errors do not disclose the hidden injection boundary. |
| Latency | A bounded delay at a selected dispatch or observation boundary. Tests cancel at explicit before/after-native rendezvous and independently check different target effects under the same caller-cancellation signal. Controller RPC deadline tests separately preserve public timeout uncertainty. |
| Stale video | Reuse an earlier actual native PNG at a later capture. The new render challenge rejects it; no verified observation/reference is issued. The failed attempt stays recorded. A caller may explicitly request a later clean frame; there is no internal retry. |
| Resolution change | Change actual Chromium viewport and native/preview geometry at an observation boundary. New PNG dimensions/transforms are checked; old references fail after resize and after resizing back. |
| Dropped key release | Send real native `keyboard.down` and deliberately omit the primary `up` for an advertised complete press. The fault trace records the omission; PRO-323 compensates in the input worker’s `finally`. Explicit `ReleaseAll` and reconnect also attempt all supported releases. |
| Controller termination / restart | Kill a real scripted-controller process before native dispatch or after dispatch but before acknowledgement delivery. Both receive no acknowledgement. Restart is explicit with a new PID/epoch and no automatic replay, against the same live browser/context/page. |

`open_fault_simulator(schedule, spec=optional_task_spec)` composes the original
foundation target or any existing task with these hooks. Pass only `run.backend`
and the ordinary public task to a policy. `run.snapshot_json()`, `run.engine`,
`run.episode`, reconnect and `fault_manifest` are evaluator controls, never tools.
The committed tests demonstrate a task completing through an ambiguous radio
selection followed by ordinary HID and its independent target-state grade. A
separate paired final-action test gives identical public uncertainty while the
private grader distinguishes incomplete from succeeded target state.

## Genuine controller process boundary

`simulator.controller.run_controller` is a bounded test/evaluator supervisor. The
child owns the scripted policy, `execute_step`, and its transient controller state.
Its pipe backend can request only status/observe/send public records. The parent
owns the persistent Playwright driver and Chromium target, validates public RPC
records, and services those operations. It does not send the child schedules,
oracle state or private traces. A child that merely echoed parent decisions
would not establish controller termination; this child actually executes the step.

The protocol uses bounded JSON lines, strict version/epoch/request IDs, public
record serialization (including PNG bytes), one outstanding RPC and a bounded
private stderr tail. No pickle, IP server or arbitrary command interface is used.
The evaluator controller currently supports Linux and macOS through POSIX pipes
and process signals; Windows controller support is not established.
The child explicitly activates the existing dev dependency `pytest-socket` before
application imports and checks both IP families are blocked. The evaluator helper
rejects concurrent controllers on the same harness; this is not a production
target lease. Cancelled RPC reads drain their correlated reply before another
step, without leaving a blocking reader thread. Parent service waits are capped
by the ordinary 10-second RPC limit for status/observe, and the action's own
declared timeout for input. The child budgets the correlated send reply through
the original action deadline plus bounded native cleanup and transport allowance;
a permitted long hold is not cut off by the ordinary RPC timer. Child-side
operator interruption stops further claims but does not immediately cancel an
already-submitted parent-owned native hold; that may finish at its duration or
action deadline. There is no hidden restart or
resend. Tests await actual SIGKILL exit, compare PIDs/epochs, and verify that the
same browser, page, context, counter and boot count survive.

This demonstrates termination of the controller while its target driver survives.
It does not demonstrate parent-driver failure recovery, durable checkpoints,
exactly-once effects or a production recovery agent. The parent finishes or cancels
its current service wait before an explicit replacement controller starts. Native
effects may still finish after Python cancellation. [Input control](input-control.md)
owns those commands and retains target quarantine across replacement controllers.
A trusted explicit resolution is required before the new controller can dispatch.
[Journaling and bounded steps](journal.md) now preserve local intent, budgets and
ACK/checkpoint evidence across death. Benchmark orchestration remains PRO-325.
[PRO-322 recovery](recovery.md) now reconnects and
reconciles with an offline fake image policy under persistent host limits.
Scripted paths establish deterministic fixture behavior, not
model generalization or hardware reliability.

## Availability and bounded observations

Backend status, task grading, task reset and lifecycle servicing share effective
availability: logical connection, browser connection, live page and open session.
Out-of-band browser/page closure marks the session disconnected and invalidates
its reference. Grading checks this before a cached verdict, clock or target state;
reset checks before mutation. A previously legitimate verdict is retained as
historical evaluator evidence, but `grade()` cannot return it while unavailable.
It is not a new observation. Healthy terminal latching remains unchanged.

Only an injected recoverable outage can be reconnected by this layer. Authentication
expiry additionally requires explicit refresh. Physical target death, failed task
lifecycle or capture timeout is not repaired through this seam; close the context
and open another. Reconnect does not clear task milestones, cached grades, elapsed
deadline or held input. After a healthy reconnect a retained terminal grade remains
the prior latched verdict, not a fresh verification; healthy reset defines a new run.

Observation lock acquisition and repaint/screenshot each have their own
five-second local deadline; queueing does not consume the capture budget.
A queue timeout does not mutate another lock owner's reference. Once capture has
started, interruption invalidates it; the capture owns its read task, closes its
active page and collects that read with a separate five-second cleanup budget.
Startup has a thirty-second local deadline and a five-second session cleanup
budget, including failed replacement-page ownership. It delegates page cleanup to
session teardown instead of awaiting a nested page close after cancellation.
Teardown runs after the startup timer exits; browser close and driver stop share
one absolute cleanup deadline, so neither cleanup nor the startup timer replaces
the original setup error or caller cancellation.
Replacement-page cleanup outside startup has its own five-second bound and
retains the original setup failure if closing the page also fails.
These asyncio cancellation bounds depend on cooperative local coroutines; they
are not native-command rollback or hard real-time guarantees. No dispatch deadline
or existing test assertion is relaxed. `SimulatorInfrastructureError.stage`
classifies startup/capture and retains the original exception cause and cleanup
notes for private logs. Planner/tool adapters must use the generic error message,
never forward private tracebacks, causes or controller diagnostics. A failed
challenge retains no observation and may permit an explicit later clean capture.
A capture timeout leaves the target unavailable.

The private runtime recovery hook can also reconnect a healthy surviving target
after executor death, advancing generation and releasing input without resetting
the task. It cannot re-enable a failed benchmark lifecycle; that episode still
requires replacement. A resolution fault owns its actual viewport mutation and
matching geometry commit through cancellation. Pending native work blocks input
and recovery guards; after settlement an interrupted resize remains disconnected
until explicit reconnect. The original pending-viewport failure and repaired
probe are retained privately alongside the renderer regression test.

The original startup-hang probe retained an unretrieved `TargetClosedError`
warning in private review evidence. PRO-323 owns the renderer task through native
channel closure and collects its exception. The actual unresolved-renderer test
checks bounded typed startup failure, a closed browser, no pending owned tasks
and no unhandled event-loop exception. This establishes synthetic resource
settlement, not target-effect reconciliation.

## Reproduce and retain evidence

After the existing [explicit browser setup](simulator.md#provision-once-run-offline):

```sh
uv run --locked --offline pytest tests/test_simulator_faults.py
uv run --locked --offline pytest
uv run --locked --offline python scripts/offline_smoke.py
uv run --locked --offline python scripts/offline_simulator_smoke.py
uv run --locked --offline python scripts/offline_task_smoke.py
```

Tests use real PNGs and public HID for material target effects; private selectors
only choose test coordinates or inject evaluator faults. Grader assertions compare
exact target state and traces separately from receipts. The paired ambiguity test
compares complete public receipts with only receipt time normalized. Other tests
cover seeds/logical timing noise, malformed configuration/protocol, cancelled
metadata and RPCs, real controller death, stale pixels, actual held keys and
physical availability. Startup/capture errors are retained, never retried or
reported as task verdicts. Earlier native startup evidence remains in
[the simulator record](simulator.md#evidence-and-scope).

Keep synthetic trace and all failed/successful validation logs in ignored local
`artifacts/` or `runs/`; no credential or real screen recording is required. This
campaign's manual retention review date is 2026-10-23; retain evidence through
parent grading/review, with no automatic deletion or external upload.
