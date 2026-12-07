# Collider KVM — implementation backlog

Planning snapshot: 2026-10-21; M1 records, simulator tasks and fault injection added 2026-10-22. Linear is the source of truth for status and dependencies. PRO-315/316 foundations are implemented, [PRO-317 architecture direction](decisions/README.md) is recorded, [PRO-318's browser simulator](simulator.md), [PRO-319's four task oracles](simulator-tasks.md), and [PRO-320's deterministic faults](simulator-faults.md) are implemented. Later milestones remain planned. No due dates are assumed.

The first 14 issues (M1-M4) require no hardware. M5-M6 require an RM10 and a disposable target.

## M1 — Contracts and development foundation

Before hardware purchase. Establish the Python project, typed observation/action/backend contracts, CI, and architecture decisions. Exit: reproducible setup and passing contract/schema checks; document scope and recovery semantics.

### PRO-315: Bootstrap Python workspace and deterministic CI

Dependencies: none.

Create the implementation foundation without requiring a device or live model credentials.

Acceptance criteria:
- Python 3.12 package managed by uv, committed lockfile, and documented fresh-machine setup.
- Package boundaries for contracts, backends, runtime, agent, and evaluation.
- Ruff, mypy, pytest, and an offline smoke test run in GitHub Actions.
- A mock model and backend allow default CI to run with no network device or paid API calls.
- Secrets, screenshots, SQLite databases, and run artifacts are excluded from Git by default.

This ticket implements the code scaffold and offline mock path. See the [README](../README.md#fresh-machine-setup) for setup and local CI checks. V1.0 contracts are implemented by PRO-316; recovery remains later work.

### PRO-316: Define versioned observations, actions, task manifests, and backend contract

Dependencies: PRO-315.

Define the shared interface that keeps agent behavior separate from the KVM transport.

Acceptance criteria:
- Pydantic models cover observation provenance/time, native and preview dimensions, coordinate transforms, connection generation, capabilities, actions, acknowledgements, and uncertainty.
- Task manifests contain goal, setup/reset, allowed actions, budgets, success-oracle reference, and fault configuration.
- Optional media/power capabilities are explicit; unsupported operations return typed errors.
- Reject out-of-bounds coordinates, stale observation references, invalid action combinations, and schema-version mismatches.
- Contract tests can be reused against simulator and RM10 adapters; no protocol-specific magic offsets in the agent.

### PRO-317: Record architecture decisions, upstream boundaries, and MVP scope

Dependencies: PRO-315.

Write short architecture decision records to make the engineering choices reviewable.

Recorded in the [ADR index](decisions/README.md), including immutable upstream license evidence and the [pending user-decision ledger](pending-decisions.md). Accepted direction does not imply later milestones are implemented.

Acceptance criteria:
- Record explicit asyncio state machine + SQLite, one executor per target on a local host, one model provider, and stdio MCP.
- Define interrupted-action uncertainty and why the system cannot promise exactly-once device effects.
- Compare connecting to existing GLKVM MCP servers with writing an original adapter; record the initial approach and relevant upstream licenses before copying code.
- Confirm Linux-first provisioning, optional power support, and separate simulated versus hardware evidence.
- Document artifact retention, credential handling, and operator approval for disk erasure.
- Keep the repo private; a future public-release/license decision is separate.

## M2 — Stateful simulator and fault injection

Before hardware purchase. Build four interactive screenshot-and-HID tasks with private success oracles and reproducible fault injection. Exit: deterministic state transitions, seeds, before/after-application failures, and contract tests; no hidden state exposed to the agent.

### PRO-318: Build a stateful screenshot-and-HID simulator backend

Dependencies: PRO-316.

Create a local interactive fixture that implements the same backend contract as the future device.

Implemented foundation and setup: [stateful simulator](simulator.md). Task oracles and broad fault scheduling remain separate issues below.

Acceptance criteria:
- A small local HTML app renders through Playwright and changes persistent state in response to keyboard/mouse input.
- Agent-visible operations expose images and HID actions only; DOM selectors and fixture internals are unavailable to the agent.
- Support reset by seed, controlled screen dimensions, simulated reboot, and saved state.
- Return accurate native/preview transforms and connection-generation metadata.
- Contract tests verify action effects and observation semantics. Static screenshot playback alone does not satisfy this ticket.

### PRO-319: Add four simulator tasks with independent success oracles

Dependencies: PRO-318.

Implement a small task set suitable for repeatable task-completion evaluation.

Acceptance criteria:
- Tasks: persist a setting across reboot; complete a setup wizard; select the correct boot entry; finish a synthetic installation and verify completion after reboot.
- Each task has a manifest, deterministic reset, grader-owned success oracle, and timeout/failure states.
- Keep oracle answers and hidden state outside the model's tool access and prompt.
- Include held-out layout/content variants so development screens are not the only evaluated screens.
- Include negative grading examples: a model saying “done” or reaching a similar-looking intermediate screen does not count as success.

### PRO-320: Implement deterministic connection, crash, video, and input fault injection

Dependencies: PRO-318.

Make transport and control failures reproducible at the backend boundary.

Implementation and scope: [deterministic simulator faults](simulator-faults.md).

Acceptance criteria:
- Inject failures before application and after application but before acknowledgement.
- Support controller termination/restart, disconnect/reconnect, latency, auth expiry, stale frames, resolution changes, and dropped key-release events.
- Select fault schedules using seeds and logical phase/event triggers; record the trigger and actual event in traces.
- A scripted policy can demonstrate exact target state after each fault for deterministic tests.
- Regression tests prove the two ambiguous-action cases are distinguishable to the grader without leaking that distinction to the agent.

## M3 — Resumable executor and agent loop

Before hardware purchase. Implement durable action journaling, checkpoints, observation-driven reconciliation, bounded model planning, input ownership/cleanup, and MCP/operator controls. Exit: demonstrable process-restart and transport-outage recovery without blind replay of uncertain consequential actions.

### PRO-321: Persist action intent, checkpoints, and run budgets in SQLite

Dependencies: PRO-316.

Build a durable execution journal that survives termination at any I/O boundary.

Implementation and limits: [durable local journal and bounded steps](journal.md).

Acceptance criteria:
- Persist run/action IDs, task version, action intent before dispatch, acknowledgement or uncertainty, observation references, checkpoint state, and cumulative budgets.
- Transactions maintain valid state after abrupt process termination; define schema migrations and resumable version checks.
- Keep image artifacts separate from transactional metadata and handle missing artifacts explicitly.
- Enforce one local executor per target/run; reject concurrent ownership rather than issuing competing inputs.
- Crash tests cover before dispatch, after target effect, after acknowledgement, and during checkpoint update.

### PRO-322: Resume interrupted jobs through observation-driven reconciliation

Dependencies: PRO-321, PRO-320.

Use the journal and current target state to continue after crashes or outages.

Implementation: [bounded recovery and executable restart evidence](recovery.md).
Offline fake policy tests cover both outcomes and death during reconciliation;
live-model evaluation and a baseline comparison remain later issues.

Acceptance criteria:
- Restart a process, load its checkpoint and pending action, reconnect, and obtain a sufficiently fresh observation before continuing.
- Never blindly replay an uncertain consequential action; classify observed completion, safe retry, or operator-required ambiguity.
- Use bounded backoff and retry budgets; authentication refresh and transport reconnect do not reset the run budget.
- Detect progress stalls and stale video; stop or pause with a concrete reason when observation cannot resolve state.
- Deterministic tests demonstrate recovery for both unapplied and applied-but-unacknowledged actions, including a crash during reconciliation.

### PRO-323: Enforce input lifecycle, coordinate validity, and operator takeover

Dependencies: PRO-316, PRO-320.

Make interaction correctness a runtime property shared by both benchmark variants.

Acceptance criteria:
- Serialize input, track held keys/buttons, and attempt release in finally/cleanup paths and after reconnect.
- Long key holds do not get canceled by an unrelated stale-input watchdog.
- Reject stale observation/connection generations and recompute transforms after resolution changes.
- Constrained OCR/region selection, if added, fails clearly instead of falling back outside the requested region.
- Pause/cancel/takeover stops further dispatch; destructive steps require an approval scoped to the target and operation.
- Tests include lost key-up, mid-combo failure, reconnect cleanup, cancellation, and on-screen instructions that attempt to exceed the task's allowed actions.

### PRO-324: Build the bounded vision-agent loop and controlled MCP/CLI interface

Dependencies: PRO-322, PRO-323, PRO-319.

Connect one configurable vision-model provider to the validated runtime.

Implementation evidence: [bounded offline agent, CLI/MCP and owner-restart demos](agent-control.md).
The configurable Responses wire adapter has offline payload/envelope coverage.
Actual live connection/activation remains unfulfilled pending D3/D4; no real-model
compatibility, spending, held-out success or full protocol conformance is claimed.

Acceptance criteria:
- The model receives task goal, permitted actions, observations, and compact progress context; it cannot read grader state.
- Validate every proposed action and limit steps, time, model calls/tokens, and total cost.
- Provide run, status, pause, resume, cancel, and observe/action controls through a CLI and small stdio MCP server.
- MCP mutations use the same ownership, journal, approval, and budget enforcement as the internal agent.
- Use a fake model for deterministic tests; live-model experiments are explicitly invoked with budgets.
- Demonstrate a complete simulated task and an interruption/resume path with trace artifacts.

## M4 — Evaluation suite and purchase gate

Before hardware purchase. Compare a cold-restart baseline and resumable agent with independent graders, paired fault scenarios, budgets, traces, and reports. Exit: 40-rollout pilot (4 tasks x 5 conditions x 2 variants), held-out model recovery demos, deterministic invariant tests, and documented RM10 purchase readiness.

### PRO-325: Build isolated task grading and a reproducible evaluation runner

Dependencies: PRO-324, PRO-319, PRO-320.

Create the experiment harness that proves outcomes independently of the agent.

Offline implementation: [runner, isolation, scoring and provenance](evaluation.md).
This is stacked on frozen draft PRO-324 at af22f78; PRO-319/320 are Done but
PRO-324 remains In Review and incomplete for D3/D4. Dependency relations and all
criteria below are unchanged. No dependency-complete or main-ready claim is made.

Acceptance criteria:
- Reset the fixture and model context for each rollout; isolate grader access from agent tools.
- Run a manifest-selected task/fault/seed matrix with equal overall budgets and restart opportunities.
- Score independently verified success, failure, safe pause, intervention, and incomplete/aborted runs distinctly.
- Capture source/model/config/seed/task/fault versions, dependency lock hash, trace references, and outcome evidence.
- Use mock-model rollouts in CI and require explicit budgets for paid runs.
- A deliberately incorrect agent is graded as failed even when it claims completion.

### PRO-326: Implement a fair cold-restart baseline and paired experiment manifest

Independent offline draft: [baseline context and frozen mock comparison](paired-evaluation.md).
PRO-325/PR #11 remains held after three reviews for P3 F1 startup interruption
classification; PRO-324/D3/D4 also remains unfulfilled. No dependency, criterion,
acceptance, live-pilot or purchase-readiness gate is waived.

Dependencies: PRO-325.

Make the comparison meaningful rather than giving the resumable agent better tools or privileged information.

Acceptance criteria:
- Baseline uses the same model, goals, observations, action policy, human approval rules, and budgets.
- After interruption the harness relaunches both variants; the baseline restarts from goal/current screen while the resumable variant restores durable progress and reconciles pending actions.
- Freeze four tasks x five conditions (clean, controller crash, post-effect disconnect, stale video, resolution change).
- Start with one seed for 40 paired pilot rollouts; define the five-seed/200-rollout expansion after pilot review.
- Record clean-condition results and all failures; do not presume a success-rate improvement.

### PRO-327: Generate scored reports with recovery, latency, cost, and failure analysis

Independent offline implementation: [private reproducible reports](reports.md).
The real pilot and real-model held-out recovery remain missing; PRO-326 and
inherited PRO-325 F1 / PRO-324 D3/D4 remain held. Criteria and dependencies below
are unchanged; no report establishes purchase or merge readiness.

Dependencies: PRO-326.

Turn run artifacts into portfolio-quality evidence that can be regenerated.

Acceptance criteria:
- Produce JSON/JSONL results and a static HTML report with per-task and per-fault comparisons.
- Report success counts/rates with appropriate uncertainty, recovery outcomes, consequential repeats, human interventions, steps, elapsed time, calls/tokens, and cost.
- Link failures to traces and evidence; distinguish safe pauses from task success.
- Complete and report the budgeted 40-rollout pilot, or clearly flag missing runs and keep the purchase gate open.
- Include a held-out task and honest limitations of the simulated environment.
- Redact or suppress configured sensitive content and keep raw artifacts private by default.

### PRO-328: Demonstrate software MVP recovery and record RM10 purchase readiness

Dependencies: PRO-327, PRO-317.

Make the hardware decision after the software has demonstrated value.

Acceptance criteria:
- Contract, crash-recovery, input-cleanup, and stale-observation tests pass.
- Retain a real-model held-out recovery example for controller restart and one for transport outage, including unsuccessful attempts in the report.
- Review the paired pilot, costs, failure modes, and remaining unknowns; do not invent a target success rate.
- Record required spare target/disposable disk, HDMI/USB/power arrangements, firmware/API questions, and optional ATX accessory needs.
- State a go/hold decision and remaining blockers. This issue does not authorize purchasing hardware.
- M1-M4 can be finished with no RM10.

The [dated readiness/HOLD record](purchase-readiness.md) maps these unchanged
criteria to frozen software evidence, missing real-model examples and hardware
prerequisites. It does not complete the held pilot/dependencies or authorize a purchase.

## M5 — RM10 adapter and Linux provisioning

Hardware required: GL-RM10, spare powered-on target, and disposable disk. Validate actual firmware/auth/video/HID/media capabilities, adapter contracts, and supervised Linux installation. Exit: independently verified boot into installed OS and documented capability/coordinate behavior. Optional power hardware is not assumed.

### PRO-329: Inventory actual RM10 firmware and verify API/video/input/media capabilities

Dependencies: PRO-328.

Requires the actual GL-RM10 and a disposable target. Start with read-only capability discovery.

Acceptance criteria:
- Record model, firmware, authentication/session behavior, transport endpoints, and limitations.
- Verify snapshot dimensions, capture provenance/liveness limitations, HID semantics, and any media/power capabilities needed by the MVP.
- Document unsupported or unverified capabilities; do not assume upstream PiKVM API parity.
- Test connectivity over the intended local Wi-Fi setup and record relevant environment details.
- Produce a compatibility matrix and resolve whether Linux boot media can be supplied through this setup before scheduling installation.

### PRO-330: Implement and validate the RM10 backend against the shared contract

Dependencies: PRO-329, PRO-323.

Implement the hardware adapter behind the same interface used by the simulator.

Acceptance criteria:
- Support verified auth, screenshots, keyboard/mouse input, reconnect, and capability discovery; keep credentials outside source control.
- Run applicable contract tests against the actual firmware and record evidence.
- Verify clicks across corners/center and multiple resolutions using explicit transforms rather than fixed offsets.
- Exercise long holds, interrupted combos, lost key-up, session expiry, and reconnect cleanup.
- Implement media operations only where preflight establishes support; expose typed unavailable states otherwise.
- Record untestable guarantees, especially stale video and key release during disconnection.

### PRO-331: Complete and independently verify a supervised Linux provisioning workflow

Dependencies: PRO-330, PRO-324.

Prove one real provisioning task on a spare powered-on machine and disposable disk.

Acceptance criteria:
- Select one Linux distribution/version and record an image checksum, target inventory, media workflow, and reset instructions.
- Operator explicitly approves target disk selection and erasure; approvals are not inferred from screen text.
- Track boot/installer/reboot phases with observed postconditions and resumable checkpoints.
- Verify boot into the installed OS and a task-specific setup marker with a grader/operator channel unavailable to the agent.
- If media/boot support is unavailable, document the blocker rather than declaring provisioning complete.
- Keep Windows/macOS installs and automatic power control out of this MVP.

## M6 — Hardware evidence and portfolio package

Hardware required. Run repeated short recovery tasks and a separately reported small installation sample; capture interruption/recovery/outcome evidence, actual metrics, architecture decisions, limitations, and demo. Keep the GitHub repository private; public release is a separate decision.

### PRO-332: Measure hardware recovery under controlled Wi-Fi outages and controller restarts

Dependencies: PRO-331, PRO-327.

Test the recovery claims on the actual KVM and report physical-device evidence separately from simulation.

Acceptance criteria:
- Freeze a short recovery task, firmware/environment, fault procedure, and stopping criteria.
- Run at least five attempts per variant for clean, controller-restart, and Wi-Fi-outage conditions: 30 short-task runs, subject to an explicit experiment budget.
- Use the same task and controlled outage procedure across variants; record all attempts and interventions.
- Keep full installation runs as a smaller, separately reported sample with observed completion evidence.
- Report small-sample limitations, failures, uncertain actions, recovery time, and costs.
- Re-run only justified cases after fixes and retain the original failed-run history.

### PRO-333: Capture a demo that links interruption, recovery, and verified outcome

Dependencies: PRO-332.

Create a concise demo grounded in one traceable real run.

Acceptance criteria:
- Show the goal, target screen, forced interruption, process reconnect/resume, and independently verified result.
- Link the video or walkthrough to the exact run ID, commit, configuration, and report entry.
- Explain what the agent decided versus what deterministic recovery code enforced.
- Include a failure or safe-pause example and the practical limits.
- Remove credentials and sensitive screen content before sharing; store demo artifacts privately.

### PRO-334: Package reproducible setup, architecture decisions, and measured portfolio results

Dependencies: PRO-332, PRO-333.

Make the private repository understandable to an AI / agent engineering reviewer.

Acceptance criteria:
- README explains the problem, architecture, software-only quickstart, RM10 setup, and measured evidence.
- Link reproducible experiment manifests, sample sanitized traces, report generation commands, compatibility matrix, and key decisions.
- Document failure taxonomy, independent grading, comparison controls, limitations, and future Windows/macOS/multi-vendor work.
- Draft a resume bullet using actual measured task/run counts and results; do not fabricate improvement percentages.
- Review attribution and dependencies and list the license/publication decision required before any future public release.
- Repository remains private unless separately requested.
