# ADR 0002: Action evidence and recovery uncertainty

Date: 2026-10-22  
Status: Accepted; bounded offline recovery implemented in PRO-322.

## Context

A target can apply input before an acknowledgement disappears. A journal or
timeout alone cannot distinguish that outcome from input never being applied.
The [v1 contract](../contracts-v1.md) preserves this uncertainty.

## Current evidence boundary

Strict [proposals and actions](../../src/collider_kvm/contracts/actions.py)
reject invalid schema combinations. The [runtime](../../src/collider_kvm/runtime/__init__.py)
binds run/action, target, observation, and connection identifiers; the planner
does not select them. Under its dispatch lock, the [mock
adapter](../../src/collider_kvm/backends/mock.py) validates current state and
consumes the observation reference **before target I/O**. Failures or
cancellation do not restore it. Pre-I/O validation rejection leaves it available.
Other adapters must preserve this contract.

Acknowledgement correlation fields echo the submitted action, including stale
generation or wrong-target rejections. Query backend status for current state.
Malformed or mismatched replies become uncertain at the runtime boundary.
`rejected/not_applied` means validation prevented dispatch;
`uncertain/unknown` means the effect is unresolved. `accepted/unknown` records
transport acceptance, while `applied/applied` records input evidence. Neither
establishes task success. Timeout and transport failures cannot establish
non-application.

The mock reports unknown frame liveness. A fresh observation ID, image hash,
changed pixels, or receipt time is insufficient evidence of live video.
The [simulator](../simulator.md#render-evidence-and-provenance) verifies a newly
painted challenge in its native screenshot and labels the evidence simulator-only;
it establishes no physical video/device liveness.

The action timeout is a cancellation deadline. The runtime requests cancellation
and awaits adapter cleanup, which can exceed the deadline or prevent return if
cleanup never finishes. It does not detach dispatch or automatically replay it.
Caller cancellation propagates; local cancellation does not roll back the
remote effect. [PRO-323](../input-control.md) retains owned native work and
persistent target quarantine across later runs until trusted explicit resolution.

## Recovery decision

SQLite can atomically commit local records, but cannot atomically commit an
external device effect with those records. A crash before recording an
acknowledgement can leave identical pending intent whether input happened or
not. Therefore the system cannot promise exactly-once device effects.

The durable executor persists intent before I/O and retains pending/uncertain
actions, ACKs, checkpoint progress and budgets across death. [Recovery](../recovery.md)
reconnects, requires independently fresh public images and settled native work,
then records a separate immutable disposition under fixed trusted host policy.
Repetition requires explicit host repeatability permission for that operation in
a nondestructive phase; an unmet visual postcondition does not establish
nonapplication. Consequential or unclassified ambiguity requires operator review.
Target-marker settlement uses a committed journal decision and exact cross-store
proof; restart repairs interrupted settlement before obtaining new evidence.
Attempt/backoff/retry limits and the original budgets persist across process death
and auth refresh. Continuation creates a new plan/Action/approval through the normal
step path. Original ACKs are never upgraded into invented dispatch certainty.

## Alternatives and consequences

Blind replay after timeout can duplicate consequential effects; treating an
acknowledgement as success can hide target failure. Preserve uncertainty instead.
An [independent evaluator](../../src/collider_kvm/evaluation/smoke.py) grades
target state separately. The planner receives only public task/observation
records, never fixture controls or oracle answers. This is a package boundary,
not an OS sandbox.

The [four simulator task graders](../simulator-tasks.md) now verify task-specific
target milestones, including required reboot persistence. Their scripted HID
paths and negative examples establish fixture behavior. The recovery restart demo
uses an offline fake template-image policy and independent native checks; neither
establishes live-model performance or hardware compatibility.
