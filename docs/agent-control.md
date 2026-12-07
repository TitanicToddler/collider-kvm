# Bounded offline agent and controlled local interfaces

PRO-324 adds a host-owned `JobService`, persistent loop/command limits, strict
public planning records, CLI clients, and a small stdio MCP bridge. The shipped
provider is an **offline fake**. A configurable Responses wire adapter is tested
with injected byte transports; there is no shipped live HTTP transport, account
selection, credential discovery, or live activation flag. D3/D4 in the
[decision ledger](pending-decisions.md) remain unresolved. Consequently the
live-provider connection portion of PRO-324 is **not fulfilled** by this patch.

## One host, one durable path

`JobService` owns the original `Journal`, `DurableExecutor`, backend, trusted
`OperatorContext`, and provider. CLI and MCP clients attach to its private Unix
socket. They cannot supply a journal path, provider, model, budget, host phase,
approval, recovery policy, or fixture control. Startup configuration is a trusted
host operation. The shipped factory creates only disposable mock/browser targets.
The same-user POSIX run/target/database owner remains held by the host.

Every planned or manual action uses durable preparation, the current view and
control epoch, allow-list/contract validation, existing approval policy,
marker-before-intent, native ownership and ACK handling. `prepare_action` accepts
only this owner's process-local live observation; a retained PNG or old
observation ID cannot recreate authority. A new observation supersedes the view.
Manual input and the loop consume the same persistent step/action budgets.

The provider receives only `AgentTask`, the public PNG/geometry/reference, and up
to four recent public operations/ACK statuses plus an action count. It receives
no grader, DOM, selectors, private snapshots, oracle references, checkpoint JSON,
target ledger, approval token or recovery policy. `Decision` is strict JSON:
`kind` is `action` with an `ActionProposal`, or `complete` with a null proposal;
`reason` is bounded. Duplicate keys, extra approval/tool fields, unsupported
operations, malformed provider output and disallowed task actions fail closed.
`model_complete` always has `completion_verified:false`. Only the independent
evaluator can establish task success.

## Start and control an offline job

Create a new private socket directory (`0700`), and save a host configuration:

```json
{
  "run_id": "choose-a-new-unique-run-id",
  "journal": "/absolute/private/path/runs/example/run.sqlite",
  "backend": "mock",
  "max_steps": 20,
  "max_commands": 128,
  "retain_images": false
}
```

Use a fresh run ID/journal for each newly created synthetic target. The mock
default script sends ENTER, then declares unverified completion. From the repo,
after the [pinned setup](../README.md#fresh-machine-setup):

```sh
mkdir -m 700 /tmp/collider-agent-example
uv run --locked --offline python scripts/offline_agent.py host \
  --config /absolute/private/path/host.json \
  --socket /tmp/collider-agent-example/host.sock
```

In another terminal:

```sh
uv run --locked --offline python scripts/offline_agent.py status --socket /tmp/collider-agent-example/host.sock
uv run --locked --offline python scripts/offline_agent.py run --socket /tmp/collider-agent-example/host.sock
uv run --locked --offline python scripts/offline_agent.py pause --socket /tmp/collider-agent-example/host.sock
uv run --locked --offline python scripts/offline_agent.py resume --socket /tmp/collider-agent-example/host.sock
uv run --locked --offline python scripts/offline_agent.py cancel --socket /tmp/collider-agent-example/host.sock
```

The very short mock may finish before pause. The browser demo below pauses during
a pending fake request. `observe` returns a PNG encoded in contract JSON and an
observation ID. On a ready job, manual input uses that exact current ID:

```sh
uv run --locked --offline python scripts/offline_agent.py action \
  --socket /tmp/collider-agent-example/host.sock --request-id unique-input-request \
  --observation-id CURRENT_VIEW_ID \
  --proposal '{"operation":{"kind":"key_press","key":"ENTER"},"risk":"low"}'
```

All mutations accept `--request-id` (a UUID is generated if omitted). The host
commits a request ID/digest before work. Reusing it with identical arguments
returns cached metadata or `request_incomplete`, never a second dispatch. Reusing
it with different arguments is rejected. PNG responses are not cached in SQLite;
a repeated observe request asks the caller to request a new view. `status` is
read-only admission and reports cumulative usage, gates and pending work.

The installed `collider-kvm` command and `python -m
collider_kvm.interfaces.cli` provide the same operations. Use the script forms
for the import-time Python IP-socket guard. No browser or package provisioning
occurs during execution. Simulator startup requires an explicit offline decision
script and supports catalog kind/seed/variant; those private selections are not
passed to the provider. This does not make a script generalize across layouts.

The host owns the live target. Restarting CLI/MCP frontend processes preserves
it. Restarting the shipped `host` factory creates a new target and cannot reopen
the old target's journal. A trusted embedding must reconnect the same surviving
backend identity for owner-process recovery, as the demo does through bounded
pipes. No target reconstruction or automatic identity substitution is claimed.

## Pause, approval and interrupted ownership

Execution ownership is separate from durable phase. A loop, manual action,
observation, prepared host continuation, or active reconciliation has one task
and admission token. Rejected/busy commands record their own result and consume
the same command allowance; they cannot mutate another owner's phase. Run checks
shared operation availability and host control before becoming running. Short
SQLite admission transactions serialize phase/step metadata with host stops;
none is held across provider or native I/O. A stop before the first step leaves
ready with no step/model/input charge, and never clears the host's stop.

Agent pause promptly revokes the active owner's epoch, then cancels its task.
The journal retains a separate `recovery_required` flag through paused state,
settlement, close and reopen. An active reconciliation can be paused even while
its durable phase is interrupted. Socket EOF/MCP cancellation revokes the exact
operation owned by that client; abandonment of a rejected client cannot revoke
somebody else's execution. Once resume finishes reconciliation and acknowledges
an accepted background continuation, that loop outlives the frontend just like
run; explicit pause/cancel stops it.

Pause attribution binds the token/epoch to run, canonical journal path, target,
startup policy/provider binding, and the exact target intent/marker/claim epoch
when present. Generic resume validates the same attribution in both stores and
the immutable intent. It never calls unconditional host resume, deletes a marker,
grants approval or refunds a charge. For a clean own pause it can start a new
step. For an own pause with uncertain input or interrupted reconciliation it
retains quarantine, enters interrupted state and invokes the existing bounded
reconciler. Only that reconciler's existing fresh/native evidence, fixed host
policy and exact proof can resolve the pending outcome. Original ACKs stay
unchanged. An exact committed own-resume event also repairs owner loss between
its target-ledger commit and journal phase write without incrementing the epoch
again; later host transitions, new intents or different provenance deny repair.

The transfer returns exactly `pause_epoch + 1`, including repair. A resume never
adopts a later ledger read. Clean resume keeps its paused provenance until loop
admission atomically checks that exact epoch. Recovery phase writes, reconciler
entry and recovered-loop admission also check it before assessment/resolution or
input. A private `resume_epoch` retains unfinished recovery/loop authority across
owner loss; a new run, resume, manual action or pause cannot replace it with a
later host epoch. Successful loop admission/completion consumes the handoff.
The same epoch reaches durable preparation and planning. Standalone trusted
executor/recovery calls may omit the optional expected epoch and keep their
existing fresh-entry behavior. Transactions hold only short metadata operations;
provider/native waits remain outside them.

Host pause/cancel/takeover, phase changes, mismatched provenance, unavailable
claim attribution and legacy paused records without the new binding remain
trusted-intervention gates. No general reset is added. A reopened running/working
job becomes interrupted; a lost exact process-local approval handle becomes
operator_required. Consequential ambiguity and unknown/unsupported recovery
liveness remain operator-required or exhausted according to the original bounded
policy. The ordinary mock's unknown liveness is insufficient, even though it can
now reach reconciliation after its own pause. [Host control](input-control.md)
remains a separate trust boundary, not human authentication by an interactive CLI.

Provider requests stay strongly owned after consumer cancellation/timeout; late
usage may settle the existing reservation, but late output has no dispatch or
resolution continuation. Backend native work keeps its existing ownership and
quarantine. Revocation prevents new authorized work; it cannot roll back submitted
input, immediately stop remote/native commands, or prevent cleanup releases from
finishing an input effect. Resume still requires existing native-idle/current-view
proof. Close drains active tasks and refuses to release its host/journal while
provider or native work remains unsettled; a trusted embedding must honor that
refusal. The shipped host retains the owner while draining. Terminal worker IPC
reports are emitted only after close, while backend RPC is still available.
Cooperative timeouts are not guaranteed termination deadlines. These tests and
policies make no physical-device cancellation claim.

## Budgets and schema

Journal schema **3** adds `job` and `commands` in the same initialization/migration
transaction. V1 also adds the recovery tables; v2 adds only the job tables. All
original actions/ACKs, reservations, checkpoints, resolutions and usage remain.
SIGKILL migration tests prove rollback of tables and version. Job event/counter,
step, command and result consistency is checked on reopen and command entry.
Existing pre-loop actions/reservations cannot be assigned invented historical
loop budgets: starting a job from such a journal is explicitly rejected.

Startup binds provider fingerprint/declared resources, host scope, recovery
policy, maximum steps and command count. These lifetime settings cannot change
on reopen. Each decision/manual attempt consumes a step before observation or
inference. Existing action, wall-time (including downtime), model-call/token and
integer micro-USD limits remain authoritative. Model resources are reserved
before transport I/O; unknown results retain the bound and known usage charges
the component-wise maximum of reserved/actual. Lower usage does not refund it;
truthful overruns block input/further calls. The original conservative action
preflight also precedes final completion inference: using the last permitted
action can therefore stop at `exhausted` without another completion claim.

Status and stop controls remain available after budget exhaustion. When the
command count is full, pause/cancel can still record control/phase evidence
without allocating another request/result row; they grant no input authority.
Repeated input requests cannot bypass the cap. Socket admission is at most eight
clients with a five-second initial read deadline and a 64 KiB request limit;
replies are bounded to 4 MiB. The socket is `0600`, atomic bind never replaces an
existing path, and cleanup removes only the original socket inode. This is a
same-user local interface, not network authentication or a distributed lease.

## Responses wire adapter and live boundary

`ResponsesConfig` requires an explicit model string, input/output token upper
bounds, integer per-token cost upper estimates and timeout. `ResponsesProvider`
accepts a trusted injected `send(payload)->bytes` transport. It encodes the public
PNG as a data URL, requests one JSON object with tools disabled, disables response
storage/streaming/automatic truncation, and validates completed assistant text
and usage. Payload and envelope tests use synthetic bytes only. Wire fields were
checked against the official [Responses create reference](https://developers.openai.com/api/reference/resources/responses/methods/create)
and [image-input guide](https://developers.openai.com/api/docs/guides/images-vision).

The declared input/cost estimates are trusted upper estimates, not verified
tokenization, pricing or billing. Leading reasoning items are currently rejected; declared input/cost bounds can
overrun before actual usage is available, so there is no verified per-call live
spending guarantee. No real model's modality/schema compatibility,
account access, credential handling or spend enforcement has been tested.
Selecting this wire format does not select an account or authorize OpenAI API
use. D3/D4 must select those details before a live transport is implemented and
explicitly activated with approved budgets. Agent-facing controls cannot do it.

## Narrow stdio MCP surface

Start a bridge attached to the existing host:

```sh
uv run --locked --offline python scripts/offline_agent.py mcp --socket /tmp/collider-agent-example/host.sock
```

This original standard-library bridge pins the **legacy 2025-11-25** lifecycle:
initialize, initialized notification, ping, tools/list, tools/call and cancellation
notifications, over newline-delimited JSON-RPC. Tools are exactly run, status,
pause, resume, cancel, observe and action, with strict bounded arguments. Observe
returns an MCP PNG image block plus public metadata. Stdout contains protocol
messages only. No batch requests, prompts, resources, approvals or fault tools
are exposed. Sessions are bounded to 256 distinct request IDs, eight active
requests and 64 KiB incoming frames. Duplicate keys/IDs and invalid framing fail
closed. Cancellation/EOF closes the corresponding host RPC.

The implemented behavior follows the pinned [legacy lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
and [legacy tool schema](https://modelcontextprotocol.io/specification/2025-11-25/server/tools).
The newer [2026-07-28 protocol](https://modelcontextprotocol.io/specification/2026-07-28/basic/index)
uses stateless discovery. This server returns method-not-found for
`server/discover`; a client must support legacy fallback. No current-protocol,
official-SDK, full-conformance or untested third-party-client compatibility claim
is made. This deliberately narrow original bridge is a reversible deviation
from the proposed SDK integration; it adds no dependencies. Future SDK adoption
must retain this same host service, tests and authority boundary.

## Reproducible evidence and acceptance limits

```sh
uv run --locked --offline pytest tests/test_agent_loop.py tests/test_agent_provider.py tests/test_agent_interfaces.py tests/test_agent_persistence.py
uv run --locked --offline python scripts/offline_agent_demo.py --output artifacts/my-agent-demo
```

Use a fresh output directory. The demo completes catalog setup-wizard
dev-classic/seed 7 with five visible-coordinate clicks, pauses during inference,
resumes through a different CLI process, and grades the actual fixture only
after the policy ends. The fixed script is derived from public goal/screens,
not a hidden grader/DOM answer. It is a development example, not held-out vision
performance. Separate before/after-application outage traces SIGKILL the actual
job owner before ACK delivery, then create a different owner process against the
same parent-held browser. Public PNG templates drive assessment. The original
missing ACK remains unchanged; before-application takes one bounded continuation,
after-application completes without another input request. The independent
parent checks native fixture state after recovery.

Private evidence contains `report.json`, per-process PID/exit/guard/input counts,
journals and retained PNGs, including failed attempts. It stays in ignored local
storage through parent review; manual retention review is **2026-10-23**. No
upload, deletion automation or sensitive real-target capture is added.

| PRO-324 criterion | Evidence / remaining limit |
| --- | --- |
| Public goal/actions/PNG/progress, no grader | Narrow provider protocol, payload tests, public-image fake demos; live provider connection remains D3/D4 work |
| Validate proposals; bound steps/time/calls/tokens/cost | Existing executor plus persistent job limits; adversarial/timeout/usage tests; live billing not verified |
| CLI and small stdio MCP controls | Real host/client subprocess tests, pinned legacy protocol and strict seven-tool inventory |
| Same ownership/journal/approval/budget gates | One host service; duplicate/stale-reference/control-race and exact prepared-continuation tests |
| Deterministic fake default; explicit live activation | Fake default implemented; no live activation shipped or authorized |
| Full simulated task and interruption/resume traces | Wizard completion with independent grade; owner SIGKILL/outage before and after application, preserved original ACK and cumulative budgets |

The benchmark runner/matrix, held-out real-model trials, billing calibration,
hardware/provisioning, credentials, source publication and licensing changes are
outside this patch.

## Round-one control corrections

The parent validated R1–R4 at c110eff with six failure reproductions and a
positive recovery control. The correction does not replace the acceptance table
above or fulfill D3/D4. [Ownership/provenance regressions](../tests/test_job_control_regressions.py)
cover rejected concurrent commands, host-stop admission races, own-pause recovery,
continuation interruption and mismatched attribution. [IPC regressions](../tests/test_job_recovery_ipc.py)
cover real Unix/MCP cancellation during reconnect/assessment, retained late native
work, manual abandonment and different owner-process IDs around pause/reopen.
Synthetic verified mock metadata is a test-only liveness attestation, not hardware
proof. Existing unsafe dead-end expectations were replaced by bounded-recovery
checks: unsupported liveness retains its unresolved gate rather than replaying.
Successful and failed correction logs and private fixtures remain retained through
parent review, with the existing 2026-10-23 D6 review and no automated deletion.
