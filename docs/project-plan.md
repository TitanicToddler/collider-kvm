# Collider KVM — project plan

Status: Python foundation, v1.0 contracts, browser simulator/tasks/private oracles, deterministic faults, durable journal/steps, [bounded recovery](recovery.md), native input/control, the [offline bounded agent with CLI/legacy MCP](agent-control.md), and an [offline evaluation runner](evaluation.md) are implemented. PRO-325 is stacked on the frozen draft PRO-324 dependency; that issue remains In Review and incomplete for D3/D4 live connection/activation. The cold-restart baseline, paired pilot, reports and hardware validation remain planned. Scripted paths do not establish real-model performance. See [contract semantics and adapter tests](contracts-v1.md).
Created: 2026-10-21.

PRO-326 now adds an independently useful [offline cold-context baseline and
frozen paired mock control](paired-evaluation.md). PRO-325/PR #11 remains held
after its final third review for P3 F1 startup cancellation/deadline reporting;
it is not accepted or corrected here. The live pilot, reports and purchase gate
remain planned/held, alongside PRO-324's unmet D3/D4 live connection work.
Owner: Matt. Primary career focus: AI / agent engineering.

PRO-327 adds [private offline derived reports](reports.md), preserving raw
classifications and missing live evidence. The actual pilot, real-model held-out
recovery, inherited correctness/dependency holds and purchase gate remain open.

- Linear project
- [Private GitHub repository](https://github.com/TitanicToddler/collider-kvm)
- [Architecture decision records](decisions/README.md)
- [Pending user decisions](pending-decisions.md)

## Outcome and scope

Build a computer-control agent that can resume an interrupted job through a KVM connection, and an evaluation suite that measures whether it actually completes the job. The portfolio evidence is a reproducible comparison of a simple screenshot/action agent with a resumable agent under controlled failures.

Start with a software-only environment, then validate one GL.iNet GL-RM10 and one disposable Linux target. Windows, macOS, multiple machines, and additional KVM vendors are follow-on work. A successful simulator run is not evidence of RM10 compatibility.

## MVP

### Software MVP — no hardware purchase required

1. A stateful desktop/setup simulator with four tasks, rendered screenshots, keyboard/mouse input, and a private independent grader.
2. A typed backend contract covering observations, input, connection health, capabilities, and optional media/power operations.
3. A durable executor that records action intent before dispatch, checkpoints progress, and resumes after a process crash or connection interruption.
4. A vision-model agent using one configurable provider/model, with explicit action validation, task budgets, cancellation, and operator takeover.
5. A benchmark runner comparing a cold-restart baseline with the resumable agent using the same model, task goals, action space, budgets, and fault scenarios.
6. CLI commands, structured traces, and a static report that can be reproduced from documented commands.

All six items belong to the software MVP. Building a thin MCP wrapper alone does not meet the MVP.

### Hardware MVP — after the purchase gate

Use an RM10 to complete one supervised Linux installation on a spare target/disposable disk, recover from an agent-process restart and a KVM network outage, and verify the installed system after reboot. The target starts powered on; automatic power control is optional and must be capability-tested. Media mounting, boot navigation, and installation support must be established against the actual device and firmware before promising unattended provisioning.

The agent's target interaction is through screenshots and KVM input/media capabilities. A separate evaluator may use an isolated test-only channel to verify the outcome; that channel must never be available to the agent. Host-side fixture inspection is likewise grader-only.

## Architecture and contracts

Goal + task manifest -> model planner -> validated action -> durable executor -> backend -> target.
The evaluator observes target outcome and run traces separately; it never supplies hidden state to the planner.

Use an explicit asynchronous state machine rather than a general workflow framework in v1. Typical states are observing, planning, dispatching, reconciling, verifying, paused, succeeded, canceled, and failed.

- Observation: observation ID, received time, capture time when known, capture provenance, native/preview dimensions, coordinate transform, image reference, connection generation, and freshness confidence. A different image hash or a newly assigned ID alone does not prove a live frame.
- Action: run/action IDs, target ID, expected observation/connection generation, typed input, timeout, risk class, and expected postcondition where available.
- Journal: persist intent before I/O; record acknowledgement, uncertainty, observations, budgets, and checkpoints transactionally. Store artifact references separately from event metadata.
- Recovery: a timeout can mean an action already happened. Obtain a fresh observation and reconcile the pending action before continuing. Retry only when the action is safe to repeat or its non-application is established. Pause for operator review when a consequential outcome remains ambiguous. Do not claim exactly-once effects.
- Input: serialize commands per target, reject stale coordinates, use explicit coordinate transforms, track held keys/buttons, and attempt release in cleanup and after reconnect. Cleanup while disconnected is best effort, so reconnect reconciliation is required.
- Ownership: one executor owns a target at a time on the local host. No distributed control or multi-host lease claims in v1.
- Operator control: pause/cancel/takeover and an explicit approval checkpoint before disk-erasing steps. Screen text is untrusted task data and cannot grant additional permissions.
- MCP: expose the controlled runtime through a small stdio server; observe, constrained action, job status, resume, pause, and cancel. External callers use the same journal and policy checks. They must not bypass the executor by calling raw device tools.

## Proposed tech stack

| Area | Choice | Reason |
| --- | --- | --- |
| Runtime/package management | Python 3.12, uv and a committed lockfile | Accessible ecosystem; reproducible installation |
| Contracts/configuration | Pydantic v2; JSON task manifests | Validated inputs and versioned records |
| Execution and persistence | asyncio, explicit state machine, SQLite via the standard library | Straightforward crash recovery without distributed infrastructure |
| MCP integration | Small original legacy 2025-11-25 stdio bridge currently; official SDK adoption later | Bounded tested surface through the same host-owned job; no current-protocol/full-conformance claim |
| RM10 transport | httpx and websockets as required by verified device endpoints | Isolated, testable device adapter |
| Images | Pillow; vision-model input; OCR only if evaluation justifies it | Correct transforms before heuristic clicking |
| Simulator | Small local HTML fixture driven/rendered by Playwright | Stateful visual interactions without physical hardware |
| Model integration | One provider adapter with configurable model and recorded parameters | Keep the comparison controlled; add providers later |
| Tests | pytest, pytest-asyncio, Hypothesis, Ruff, mypy | Contract, invariant, crash, and fault tests |
| Reports | JSONL traces, JSON results, Jinja2 static HTML | Inspectable evidence without building a dashboard product |
| CI | GitHub Actions; simulator and mock-model tests | No hardware or paid model calls in default CI |

Pin compatible versions during M1 rather than treating these package names as a tested dependency set. No cloud control plane, Kubernetes, vector database, multi-agent orchestration, or frontend framework is required for the MVP.

## Milestones and exit gates

Milestones are ordered, with no assumed calendar deadlines. Estimate a schedule after M1 establishes the fixture and model integration costs.

| Milestone | Hardware | Exit gate |
| --- | --- | --- |
| M1 — Contracts and development foundation | None | Reproducible Python project, CI, versioned contracts, and architecture decisions |
| M2 — Stateful simulator and fault injection | None | Four interactive tasks with hidden success oracles; deterministic fault scheduling and contract tests |
| M3 — Resumable executor and agent loop | None | Crash/outage recovery, ambiguous-action reconciliation, bounded model loop, and operator control demonstrated |
| M4 — Evaluation suite and purchase gate | None | Paired pilot benchmark, baseline report, held-out recovery demo, and an explicit hardware readiness decision |
| M5 — RM10 adapter and Linux provisioning | RM10 + spare Linux target | Verified device capability matrix, coordinate/input tests, and one verified supervised install |
| M6 — Hardware evidence and portfolio package | Same hardware | Repeated hardware recovery experiments, replayable artifacts, demo, and honest limitations |

M1-M4 are the full pre-purchase work package. M5-M6 turn the software project into a hardware-validated system.

## What to build before buying the GL-RM10

Build a simulator whose controls change persistent state; static screenshot replay alone cannot test action consequences. Suggested tasks:

1. Configure a setting and verify it persists after a simulated reboot.
2. Complete a multi-screen setup wizard, with back/next navigation and validation errors.
3. Select the intended boot entry and reach the installer.
4. Complete a synthetic installation workflow and verify its completion after reboot.

The simulator accepts only screenshots plus keyboard/mouse actions at the agent boundary. Playwright and fixture state may implement the simulator and grader, but DOM selectors, application internals, and expected answers are not exposed to the agent.

Inject failures both before an action takes effect and after it takes effect but before acknowledgement. Also exercise agent termination, stale video, authentication expiry, resolution changes, latency, and dropped key-release events. Use deterministic seeds and phase-based fault triggers so comparisons are repeatable.

Optional later bridge: a disposable VM driven by screenshots and VNC input. This can test realistic guest boot/install behavior, but is not required for the purchase gate and does not establish RM10 USB/video behavior.

### Hardware purchase gate

Proceed to hardware work after:

- Deterministic contract and recovery tests pass, including applied-but-unacknowledged actions, input cleanup, and stale observation rejection.
- The real model completes at least one held-out simulated task with process-restart recovery and one with transport-outage recovery; keep the evidence, including unsuccessful attempts.
- The paired pilot benchmark and cost/latency report exist, with baseline and resumable results reported on identical conditions.
- The RM10 purchase checklist records firmware/API questions, available spare target/disposable disk, HDMI/USB requirements, and whether optional power accessories are needed.

These are engineering readiness criteria, not a claim of a particular success rate. The simulator, journal, agent loop, and evaluation tools remain useful even if hardware selection changes.

## Evaluation design

### Baseline and comparison

Baseline: a screenshot/action loop with bounded reconnects that restarts from the goal and current screen after a process restart, without a durable progress journal. Resumable variant: the same model and tools plus persisted progress, pending-action reconciliation, and recovery logic. Both retain identical action policy, human approval rules, overall budgets, and harness restart opportunities.

Do not give the resumable agent privileged state or extra tools. Use a frozen task/fault manifest and hold out layout/content variants from development. Report clean-condition performance alongside fault recovery; do not assume the more complex agent wins.

### Initial experiment matrix

Four tasks x five conditions x two agent variants:

- No fault.
- Controller crash during an in-flight action.
- Transport disconnect after an action is applied but before its acknowledgement.
- Stale video/observation.
- Resolution change during a task.

Start with one seed per combination: 40 pilot rollouts. After fixing the harness and freezing the configuration, aim for five seeds: 200 rollouts. These are planned experiments, not completed results. Require an explicit total cost/time budget for live-model runs; an interrupted matrix is reported as incomplete, not silently reduced. Additional auth-expiry, lost-key-release, and prompt-injection fixtures belong in the deterministic regression suite.

### Scoring and artifacts

Primary metric: independently verified task success. The model's claim that it succeeded is never sufficient.

Also report recovery success by fault type, duplicate consequential actions, safe pauses, human interventions, steps, wall time, model calls/tokens, and cost. Count a safe pause separately from completed success. For provisioned Linux, verify reboot into the installed OS and a task-specific setup marker through an isolated grader or operator verification.

Each run records source commit, task/fixture/fault versions, model and parameters, seed, dependency lock hash, firmware/device information when relevant, trace, and outcome evidence. Paired summaries include per-task counts and appropriate uncertainty intervals. Small physical-device samples are described as engineering evidence, not population-level reliability.

Keep raw screen artifacts private by default. Avoid recording secrets, support configured sensitive regions/secret-entry suppression, and review artifacts before any publication. Credential values stay outside source control and logs.

## Hardware validation plan

1. Record the exact device/firmware and run read-only preflight. Verify authentication, snapshot behavior, dimensions, liveness limitations, HID semantics, and optional media/power endpoints. Do not assume upstream PiKVM compatibility.
2. Re-run the backend contract suite and input/coordinate checks on a disposable target. Test resolution transitions and key cleanup; note device-specific limitations explicitly.
3. Prove media attach/boot workflow on the actual setup. If unsupported, document the blocker and scope the first hardware demo to pre-booted recovery tasks until the workflow is validated.
4. Install one Linux distribution from a pinned, checksummed image on a disposable disk. Require operator approval for disk selection/erasure; resume from observations and installation phase checks.
5. Run controlled outages and controller restarts. Repeat a shorter recovery task to gather more data; keep full OS installs as a small, separately reported set because they are expensive.
6. Capture a demo showing the interruption, durable recovery, independent outcome verification, and report entry from the same run.

## Portfolio deliverables and non-goals

Deliverables: documented architecture and tradeoffs; typed contracts; fault fixtures; reproducible benchmark manifests; traces/report with negative results; short hardware demo; compatibility matrix; and concise setup instructions. A future resume bullet should cite measured results, task count, and failure scenarios rather than an invented improvement percentage.

Defer Windows/macOS installation, fleet scheduling, multiple model providers, automatic power control, arbitrary shell access, multi-vendor production claims, and a web management UI. Cross-platform transport contracts can be designed now; compatibility is earned with later tests.

The repository remains private. Preparing portfolio artifacts does not authorize changing visibility or publishing recordings. Decide the project's license and dependency/code-reuse policy before any public release.

## Related work and references

These projects establish useful KVM connectivity; Collider KVM's proposed emphasis is resumability and independently scored task-level recovery:

- [kennypeh85/glkvm-mcp, reviewed revision](https://github.com/kennypeh85/glkvm-mcp/tree/b5102d024a33b277d30f9d29ae3f722eed8b53f4)
- [GlassOnTin/glkvm-mcp, reviewed revision](https://github.com/GlassOnTin/glkvm-mcp/tree/5428b802cf7e906cc2eb43d2c26ea591438ba959)
- [kvm-pilot, pinned reference revision](https://github.com/DustinTrap/kvm-pilot/tree/ecb47886d5e180135b2878934ae3ab7435e7c169)

Existing repositories have different licenses. [ADR 0003](decisions/0003-upstream-and-adapter-boundary.md) compares an existing MCP-server wrapper with an original adapter and records primary license/notice evidence at immutable commits. Start with original implementation behind the backend contract; no upstream implementation copying is authorized. Record an explicit reuse/license decision before importing source. The prior review was static plus isolated mock tests, not an RM10 hardware validation.

Primary stack documentation: [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), [uv](https://docs.astral.sh/uv/), [Pydantic](https://docs.pydantic.dev/latest/), [pytest](https://docs.pytest.org/en/stable/), [Playwright Python](https://playwright.dev/python/).
