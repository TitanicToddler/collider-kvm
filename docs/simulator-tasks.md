# Four simulator tasks and private completion graders

PRO-319 adds four repeatable tasks to the [actual Chromium simulator](simulator.md). They are original local HTML workflows driven through the existing screenshot/HID backend. The fixture has development and held-out layout/content variants, deterministic setup, and independent evaluator-owned completion rules. Scripted tests establish fixture behavior; no live-model performance, generalization rate, recovery result or hardware compatibility is claimed.

## Task set

| Task kind | Required target outcome | Examples that do not succeed |
| --- | --- | --- |
| `persist-setting` | Save the requested enabled/disabled setting, request a reboot through the UI, and retain that committed value afterwards. | A draft toggle, a saved value before reboot, or a reboot with the wrong committed value. |
| `setup-wizard` | Traverse profile, options and review screens; select the requested profile, accept the required option, and commit with Finish. | Merely opening the review, failed Next validation, or finishing with another profile. |
| `boot-entry` | Select the requested boot entry and reach its installer destination. | A selection without booting, a local destination, or a similar-looking installer reached from the wrong entry. |
| `synthetic-install` | Select the requested synthetic disk, confirm/write the installation, and verify the installed state after a UI-requested reboot. | Review, a pre-reboot “Installation complete” screen, or installation on the wrong synthetic disk. |

The wizard includes Back/Next navigation, preserved choices, and visible validation errors for missing selections/required options. Task input does not require arbitrary text entry; native button/checkbox keyboard behavior and pointer clicks work with the advertised TAB, ENTER, SPACE and ESC keys. Installation is a simulation using labelled fictional disks; it never mounts media, touches a host disk or grants destructive-operation approval.

## Composition and agent boundary

```python
from collider_kvm.simulator.tasks import open_task, task_spec

spec = task_spec("persist-setting", seed=7, variant="dev-classic")
async with open_task(spec) as episode:
    public_task = episode.manifest.agent_task()
    backend = episode.backend
    # Give only public_task and backend observations to the planner/runtime.
    # After each public HID step, the evaluator services any UI reboot request.
    await episode.service_lifecycle()
    grade = await episode.grade()  # evaluator only; never a model tool/input
```

`TaskManifest` remains the existing strict v1 contract, with opaque setup/reset/oracle references, action kinds, budgets and fault configuration. Only `agent_task()` crosses the model boundary: task ID, ordinary user goal, allowed actions and budgets. The goal may name the requested setting/profile/boot entry/disk, as a user would; it contains no grading predicate, completion milestone, private configuration or oracle reference.

`TaskSpec`, fixture configuration, snapshots, reset, lifecycle servicing and grade records belong to the evaluator. They must never be serialized into a model prompt, exposed as tools or used by an agent to inspect the DOM. The backend's public methods remain only `status`, `observe` and `send`; there is no task-specific selector, state-setter, reboot or oracle operation. This is an architectural separation, not isolation against arbitrary Python imports.

The task fixture uses the same pinned renderer, fixed package-asset route, offline browser controls, geometry transform, connection/reference rules and simulator-only render challenge as the foundation. [Fault schedules and real controller termination](simulator-faults.md) compose separately through the evaluator. The original control panel, `SavedSimulatorState` v1 schema and both existing smokes remain supported. The private task catalog/configuration/snapshot/grade records are now v2, with separate v2 storage and opaque references. This explicitly replaces the pre-merge v1 task seed semantics; old task records are rejected rather than silently migrated. No public benchmark was frozen against v1. Foundation snapshots and public contract v1 are unchanged.

## Reset, variants and lifecycle

`task_spec(kind, seed=..., variant=...)` derives the fixture configuration and manifest reproducibly. On a connected episode, `episode.reset()` starts that specification again; supplying another valid specification selects a new episode. Reset creates a fresh page, restores the neutral pointer/focus/TAB baseline, initializes task milestones and reboot counts, invalidates old observations and increments connection generation. A disconnected episode rejects reset with an infrastructure `ConnectionError` before changing its generation, specification or page. Close that context and use a new `open_task` context; reset is not a recovery or reconnection operation. Private snapshot validation uses bounded exactly representable integers and explicit state/choice values.

`dev-classic` is the development screen family. `heldout-console` changes layout, control ordering and visible content, while retaining the same task semantics and public action space. In catalog v2, seed bit 0 chooses the requested target, bit 1 independently reverses the choice order (relative to the family's baseline), and bit 2 independently chooses the initial setting value. Seeds 0..7 therefore cover all target/order/initial-setting combinations in each family. Some settings already have the requested value and require Save without a toggle; requested profiles/disks/boot entries occupy different positions within each family. A fixed-position or always-toggle policy cannot succeed across this matrix. These are stable deterministic components, not a source of random or cryptographic isolation.

Committed HID tests exercise the relevant combinations using both goal-directed and fixed strategies, including successful no-toggle setting paths. Explicit version/variant IDs keep evaluation splits inspectable; scripted held-out paths verify functionality and shortcut sensitivity, not learned-policy generalization. Future experiments must freeze their variant/seed split before measuring model performance.

Setting and installation screens offer a normal Reboot button. Its HID click records a target-side request. The evaluator calls `service_lifecycle()` between agent steps: only a recorded request triggers a browser reload, observation invalidation and new connection generation. It validates that the reloaded private snapshot belongs to the same kind/seed/variant, advances the boot count exactly once, and consumes the request before reporting completion. The service does not consult the success oracle or choose actions for the agent. A valid no-op preserves the reference/generation. Reload, validation or lifecycle-invariant failure leaves the reference invalid, disconnects the backend and propagates an infrastructure exception; it never becomes a completed reboot or task success. Tests include corrupt storage whose fallback has the default episode identity but fails the boot-count invariant. This narrow validation adds no broad fault scheduler or native-input cleanup guarantee.

Call lifecycle servicing even after a step for which the model claims completion; grade separately only if servicing completed without an infrastructure error. Once disconnected, both `grade()` and `reset()` raise `ConnectionError`; callers must close the episode and open a new context. The native reload may already have taken effect, so refusal to grade does not mean that target effects were undone. No private harness method is given to the model. A new observation is required after lifecycle changes. Public media/power remain unsupported.

Reboot preserves fixture storage and advances task milestones using the reloaded app. It does not promise a fresh hover/focus baseline; reset defines the repeatable episode baseline. Native commands can still finish after local cancellation, including after a new verified render frame. Full input cleanup, cancellation reconciliation and ownership remain PRO-323.

## Independent grading and limits

`episode.grade()` inspects validated private target state and task-specific completion milestones against the evaluator's specification. It does not accept a model's “done” claim, an acknowledgement, a screenshot label or an expected-postcondition string as evidence. Negative tests include an accepted model proposal declaring `done`, incomplete/intermediate screens, validation errors, wrong terminal choices and pre-reboot installation completion. Similar visible screens do not share completion evidence automatically.

Grades distinguish `in_progress`, `succeeded`, `failed` and `timed_out`. Completed wrong target choices produce task failure. Missing input/validation errors can be corrected while the episode remains in progress. The evaluator measures a monotonic episode deadline from the manifest's duration budget and latches terminal grades while available; a healthy reset starts a new episode/deadline. Grading checks effective browser/page and logical connection availability under the session lock before consulting a cached terminal verdict, the clock or live target state. A disconnected or physically dead target raises an infrastructure `ConnectionError`, even if it previously latched a legitimate grade or the target had looked complete. The prior verdict remains historical evaluator evidence; it is not returned as fresh grading while unavailable. Reset and lifecycle servicing use the same availability rule. Tests inject a private clock for deterministic deadline coverage without waiting for real time to expire. Browser/transport/schema failures remain infrastructure errors rather than fabricated task success/failure.

This episode helper is not the PRO-325 evaluation runner or the PRO-324 bounded agent loop. It does not enforce cumulative action/model/token/cost accounting, run a benchmark matrix, schedule faults, journal progress or reconcile interrupted actions. [PRO-321's durable executor](journal.md) separately enforces cumulative budgets and journal transitions; recovery policy remains later work. A timeout verdict does not roll back native work or guarantee prompt cancellation; callers must close the context and follow later lifecycle policy.

## Validation and smoke

After [browser provisioning](simulator.md#provision-once-run-offline):

```sh
uv run --locked --offline pytest tests/test_simulator_tasks.py
uv run --locked --offline python scripts/offline_task_smoke.py
```

The guarded task smoke executes scripted public-HID paths and independently grades target state. Private DOM bounding boxes are used only to drive test coordinates; no successful path uses state setters or browser-native selector clicks. Observations are actual decoded PNGs from the backend. Tests exercise both variant families, required milestones, negative grading and reset reproducibility. CI checks both bundled HTML assets in the wheel, the complete guarded test suite and all three smoke wrappers. Standalone probes must activate `pytest_socket.disable_socket(allow_unix_socket=True)` before importing application modules; plain Python/module/installed entry points do not activate that guard automatically.

The [existing startup-reliability evidence](simulator.md#evidence-and-scope), including the unexplained Linux Chromium SIGSEGV and incomplete reviewer attempts, remains unresolved. Passing later runs does not explain those failures. No automatic retries, integration skips or sandbox relaxations are added. Keep any future raw task captures and failed attempts private under ignored artifact storage; these smokes retain frames only in memory.
