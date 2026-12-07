# ADR 0001: Local runtime and shared control boundary

Date: 2026-10-22  
Status: Accepted architecture direction; implementation status is stated below.

## Context

The [project plan](../project-plan.md) requires reproducible recovery experiments
on one target before hardware work. The runtime must make action ordering,
interruption, budgets, and operator decisions inspectable without introducing a
distributed control service.

## Decision

Use Python `asyncio` and an explicit state machine. Planned states include
observing, planning, dispatching, reconciling, verifying, paused, succeeded,
canceled, and failed. Transitions will express dispatch and recovery policy
directly.

Use standard-library SQLite for the planned durable executor. Commit action
intent before external I/O. Each journal transition will atomically update its
event metadata, checkpoints, and cumulative budgets; acknowledgement or
uncertainty is recorded after dispatch. Keep captured media separately and store
artifact references in journal metadata. These local transactions do not include
the external target effect; [ADR 0002](0002-action-evidence-and-recovery.md)
defines that uncertainty.

Require one executor per target on the local host. Ownership enforcement must
reject competing local executors. This direction makes no distributed or
multi-host lease guarantee.

Add one future provider adapter behind the [model
protocol](../../src/collider_kvm/agent/__init__.py), with configurable model and
recorded parameters. Provider selection is pending. Keep mock models as the
default; paid experiments require an explicit total cost and time cap.

Model/provider calls also consume external resources. Planned accounting must
persist a conservative budget reservation before a paid call, reconcile known
usage afterward, and retain an unresolved reservation after a crash or unknown
outcome. Restart must not reset or refund unknown spending. Reservations do not
promise exact billing knowledge; explicit experiment budget authorization is
still required.

Expose the controlled runtime through a planned small stdio MCP server:
observe, constrained action, status, resume, pause, and cancel. MCP, CLI, and
internal callers must use the same ownership, journal, budget, approval, and
input policies. Raw device operations must not bypass this boundary.

The future agent-facing surface permits only public task/observation data,
constrained KVM actions, and job controls. Passing through the executor does not
permit agent access to SSH/BMC or other non-KVM target channels, fixture/DOM/oracle
internals, or harness fault controls. Optional OCR, if evaluation justifies it,
must derive only from the permitted image, be bounded and validated, and remain
untrusted; it grants no private-state or approval authority.

A generic MCP/agent `resume` request cannot grant operator approval or clear an
approval-required/operator-review pause. Authorization or ambiguity resolution
must come through a trusted operator channel distinct from model output and
agent-facing tools, bound to the relevant target/operation. Invoking an
interactive CLI alone is not proof of human identity. Detailed channel and pause
enforcement remains PRO-323/324/331.

## Current implementation

The [one-step runtime](../../src/collider_kvm/runtime/__init__.py) validates a
proposal, binds dispatch identifiers, checks the task allow-list, and dispatches
once. The [mock backend](../../src/collider_kvm/backends/mock.py) serializes its
own state and dispatch with an in-process lock. The [browser simulator](../simulator.md)
uses the same serialized public seam with a separate private fixture harness.
PRO-321 adds the [SQLite journal and durable one-step composition](../journal.md):
intent commits before input; checkpoints, dispatch evidence and cumulative budgets
survive process death; conservative provider reservations precede calls. Both
runtime entry points share same-user host-local run/target exclusion, with durable
database ownership and actual process-death tests. [PRO-323](../input-control.md) adds owned native input, held-state cleanup,
persistent target quarantine and trusted operator context shared by both runtime
paths. [PRO-322 recovery](../recovery.md) adds bounded image assessment, fixed host
authority, persistent dispositions and restart repair while retaining original
ACKs and budgets. PRO-324 adds the [bounded job service](../agent-control.md),
persistent loop/command budgets, private Unix host, CLI and small legacy stdio MCP
bridge. Tests/demos use offline fake policies. The injected Responses wire adapter
has no live transport/activation: D3/D4 connection and billing evidence remain
unfulfilled. The bridge pins legacy 2025-11-25 and uses the standard library as a
reversible deviation from the proposed SDK; it claims neither full conformance
nor current stateless-protocol support. All interfaces share the original durable
executor and host-only approval/recovery boundaries.

## Alternatives and consequences

A general workflow framework or distributed coordinator adds persistence and
ownership semantics beyond this single-host experiment. Multiple provider
adapters would expand the comparison before one controlled integration works.
Separate raw-device paths would duplicate policy enforcement.

The chosen boundary keeps policy reviewable and provider/transport details
replaceable. It also requires explicit transition, cancellation, ownership, and
crash tests as the durable executor is implemented.
