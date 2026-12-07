# Backend and task contract v1.0

PRO-316 defines records shared by planners, the one-step runtime, evaluators, and future simulator/RM10 adapters. These records establish an interface; they do not establish hardware compatibility, durable execution, input ownership, recovery, or task completion.

## Schema boundary

Import public types from `collider_kvm.contracts`. All records inherit `ContractModel`: Pydantic v2 strict validation, forbidden extra fields, frozen attributes, immutable tuple collections, finite numbers, and `schema_version: "1.0"`. Python constructors default the version to 1.0; an explicit different version is rejected at any nesting level. Missing versions are interpreted as v1.0, so callers must negotiate another version before using it. A version change requires an explicit migration; there is no silent downgrade.

Use `Model.model_validate_json(payload)` for portable JSON input, `model_dump_json()` for output, and `model_json_schema()` for schema discovery. JSON arrays become typed tuples and ISO timestamps become aware datetimes; Python input remains strict (lists are not tuples, strings are not numbers, booleans are not integer coordinates). PNG bytes use URL-safe base64 in JSON. Schema errors raise Pydantic `ValidationError` before dispatch. `model_construct` and `model_copy(update=...)` bypass validation; do not use them for untrusted data. Runtime/adapter boundaries revalidate received model instances.

## Observations and coordinates

An `Observation` carries an opaque ID, target ID, connection generation, host receipt timestamp, capture metadata, preview PNG bytes and an opaque artifact reference, and a `CoordinateTransform` containing both native and preview dimensions. The bytes represent the preview image. References are identifiers, never permission to resolve a host file or URL. Adapters must check decoded image dimensions and produce the declared full-frame preview; the schema does not decode PNGs or fetch artifacts.

Capture metadata distinguishes source provenance (`mock`, `device`, `adapter`, `cache`, `unknown`), optional source frame ID and capture timestamp, capture clock (`host`, `device`, `unknown`), and liveness (`unknown`, `verified`, `stale`). Non-unknown liveness requires independent evidence describing how it was established. IDs, hashes, changed pixels, and host receipt time alone do not establish video liveness. The mock deliberately reports unknown liveness, even though it renders in memory. Host-clock capture time cannot follow receipt time; device timestamps are not compared to host timestamps because clocks can differ. Naive datetimes are rejected.

Both coordinate spaces use **integer pixel indices**, zero based, with half-open bounds: `0 <= x < width`, `0 <= y < height`. Negative values, fractional values, booleans, NaN and infinity are invalid. An upper-bound check requires observation geometry; a standalone `Point` cannot validate that bound.

The v1 transform is a full-frame resize with no padding, cropping, rotation, or hidden offsets. For preview coordinate `p`, native length `N` and preview length `P`, the native index is:

```text
floor((p + 0.5) * N / P) = ((2*p + 1) * N) // (2*P)
```

This maps the preview pixel center into its containing native pixel, independently per axis. Native points pass through unchanged after bounds checking. Identity resize preserves every pixel. A 1x1 preview maps to the native center pixel (the higher center index for even dimensions). Upsampling can map multiple preview pixels to one native pixel; downsampling need not hit the outermost native pixels. No inverse or bijection is promised. Geometry is the source of truth; callers cannot provide inconsistent scale factors. The adapter alone converts native pixels to transport/HID coordinates. Agents contain no protocol-specific offsets.

Every new observation supersedes the previous reference. After successful validation, the adapter consumes the reference under the dispatch lock **before entering target I/O**, so another action requires observing again. An exception or cancellation during I/O must not restore that reference, even when the target effect is unknown. Pre-I/O validation rejections leave the reference available. A successful reconnect increments the positive connection generation. Geometry changes invalidate the prior reference, even if dimensions later return to their previous values. Implementations must track invalidation, not merely compare dimensions. None of these rules imply that the referenced image is live; liveness uncertainty remains separate.

## Proposals, actions, and acknowledgements

The planner receives only `AgentTask` and `Observation` and returns an `ActionProposal`. A discriminated operation union prevents combinations such as key input carrying pointer fields:

- `KeyPress`: one complete key/chord press and release; distinct key/modifiers and optional `hold_seconds` (zero by default), shorter than the action timeout and within the advertised hold capability.
- `PointerMove` / `PointerClick`: explicit native/preview point; left/right/middle button.
- `Scroll`: signed logical wheel detents, positive x right and positive y down; nonzero and bounded to 100 per axis.
- `ReleaseAll`: cleanup request, capability checked like other operations.
- `MediaMount` / `MediaEject`: opaque media reference where needed.
- `Power`: explicit on/off/reset operation.

A proposal includes a finite positive timeout (at most 300 seconds), declared low/consequential risk, and optional expected postcondition. Media/power require consequential risk. Risk and expected postconditions are declarations, not approvals or completion evidence. [Input control](input-control.md) supplies held-input cleanup and trusted operator policy shared by both runtime paths. The optional hold/capability fields default to zero for old records; new serialized records require the updated strict reader.

The runtime supplies run/action IDs and binds an `Action` to the target, observation ID, and connection generation it observed. The model cannot choose these dispatch fields. The runtime checks the task allow-list. The adapter serializes validation and dispatch per target and checks the current connection, latest reference, current geometry, coordinates, and capability immediately before I/O. `validate_action()` supplies these common state checks and returns native pixels for pointer operations. Stale IDs/generations, another target, disconnected state, out-of-bounds points, and unsupported operations raise `ContractViolation` internally; the adapter translates these pre-I/O rejections into typed acknowledgements. Schema failures remain `ValidationError`.

`Backend.status()` returns connection health, current geometry, and explicit capabilities. Keys and modifier codes are separate allow-lists; optional pointer, release, and media capabilities default false and power operations default empty. Unsupported and unverified capabilities must not be advertised as available. Schema-valid unsupported media/power operations return `ActionError(code="unsupported_operation")`, with `status="rejected"` and `application="not_applied"`. This guarantees no dispatch occurred for that rejection.

Acknowledgement `run_id`, `action_id`, `target_id`, and `connection_generation` always **echo the submitted action**, including when rejecting another target or an old connection generation. These fields identify the request being answered; they do not report current backend state. Call `Backend.status()` separately for current target/generation/health. The runtime retains its correlation check and treats a mismatched reply as uncertain. Acknowledgements have an aware receipt timestamp and distinguish:

| Status | Application evidence | Meaning |
| --- | --- | --- |
| `applied` | `applied`, no error | Adapter has evidence input was applied; not evidence the goal succeeded |
| `accepted` | `unknown`, no error | Transport accepted input but target effect is unknown |
| `rejected` | `not_applied`, typed error | Pre-I/O validation prevented dispatch |
| `uncertain` | `unknown`, typed error | Outcome unavailable; reconciliation needed before deciding whether to repeat |

Timeout and transport-error codes require `uncertain/unknown`. A timeout can follow an applied action. Never infer non-application or exactly-once effects from a failed acknowledgement, and never replay automatically. Backend adapters translate post-dispatch transport failures to this uncertainty; the mock maps target `OSError` (including `TimeoutError` and `ConnectionError`) and `EOFError` to correlated uncertain acknowledgements. Unexpected target exceptions propagate with the reference still consumed.

The runtime also catches `TimeoutError` / `ConnectionError` from send and uses [`asyncio.wait_for`](https://docs.python.org/3.12/library/asyncio-task.html#asyncio.wait_for). `timeout_seconds` is a **cancellation deadline, not a guaranteed return deadline**: when the scheduled timeout fires, it initiates cancellation and then awaits adapter cancellation cleanup. Awaited cleanup can extend the wait beyond the timeout, and cleanup that never finishes can prevent return. Adapters must cooperate with cancellation; blocking synchronous I/O cannot be interrupted by this mechanism. The simulator retains owned native tasks and collects their eventual results; unresolved work blocks reuse and persistent uncertainty requires trusted resolution. There is no automatic replay. Local cancellation is not remote rollback. Caller cancellation propagates; durable recording and optional observation-driven reconciliation are described in [recovery](recovery.md).

Already submitted native/remote protocol commands may remain pending and have late effects after local cancellation. The simulator [owns these tasks and held-input cleanup](input-control.md), blocks observation/reconnect while native work remains, and preserves target quarantine across new runs. Neither a fresh render nor cleanup proves target success or permits replay.

The one-step runtime returns `StepResult` with before/action/acknowledgement and optional after observation. Rejected/uncertain dispatches have no after observation; applied/accepted acknowledgements allow observing again. Malformed or mismatched acknowledgements become uncertain transport errors. A failed follow-up observation raises `ObservationError` retaining the before/action/acknowledgement evidence. Initial observation and proposal/schema failures propagate. The one-step helper has no automatic reconciliation or retry; the separate [durable recovery path](recovery.md) requires fresh evidence and trusted host authority. Evaluators separately grade target state; an acknowledgement never replaces that grade.

## Task manifests and evaluator separation

`TaskManifest` is evaluator-owned configuration. It contains task ID/version, goal, opaque setup/reset references, allowed action kinds, `TaskBudgets`, success-oracle reference, and explicit `FaultConfiguration` (none or an opaque profile reference with deterministic seed). References contain no commands, fixture state, expected answers, or inline oracle data. The private [task catalog](simulator-tasks.md) composes the four simulator manifests with seeded fixture configuration and graders. [Deterministic simulator faults](simulator-faults.md) add private seeded logical schedules, actual-event traces, and controller, connection, video, and input injection without changing the public contract.

Budgets declare positive action/time limits and nonnegative model-call/token/cost limits. Zero model calls/tokens/cost supports offline tasks. Declaring limits does not itself account for usage. The [durable executor](journal.md) enforces cumulative action/time and conservatively reserved provider resources across restart. The ephemeral helper has local ownership and allow-list enforcement without persistence or cumulative accounting. Both preserve the same public contracts; reservations do not grant permission to spend.

Call `manifest.agent_task()` before the planner boundary. This projection contains only task ID, goal, allowed actions, and budgets, with no setup/reset/oracle/fault configuration. Do not pass the full manifest to a planner. Backend/evaluator composition may hold fixture controls and independent grader state; the public `Backend` protocol contains only status/observe/send. The mock smoke uses this projection and independently grades `MockTarget.confirmed`, preserving rejection of a claimed or acknowledged success with no target effect. This is a package boundary, not an OS sandbox against arbitrary Python imports.

## Reusing the backend contract suite

`tests/test_backend_contract.py` depends only on the `backend_factory` fixture and the `BackendHarness` defined in `tests/backend_harness.py`. It does not inspect mock fixture state, expected screenshots, device endpoints, or transport offsets. `tests/conftest.py` creates fresh mock and actual browser-simulator sessions. Factories are async context managers so creation, dispatch and teardown share one event loop. An adapter test configuration can override/parametrize `backend_factory`:

```python
@pytest.fixture
def backend_factory() -> BackendFactory:
    @asynccontextmanager
    async def factory() -> AsyncIterator[BackendHarness]:
        async with make_disposable_adapter() as adapter:
            yield BackendHarness(
                backend=adapter,
                safe_operation=KeyPress(key="ESC"),  # safe supported operation
                reconnect=adapter_test_controls.reconnect,
                resize=adapter_test_controls.resize,
                disconnect=adapter_test_controls.disconnect,
            )

    return factory
```

Create a fresh isolated target/session per factory call. Run the shared module with the same Python/uv/pytest configuration; it checks portable observations, successful/rejected correlation, stale references, reference consumption, typed unsupported optional operations, coordinates, and unsafe-copy revalidation. Every shared-suite observation passes through `BackendHarness.observe()`, which verifies PNG structure/integrity, fully decodes pixels with pinned Pillow, and checks decoded size against declared preview dimensions. The negative image tests include malformed/truncated files, corrupt compressed pixels, and dimension mismatches. Image validity is distinct from frame liveness. Optional harness controls drive reconnect, disconnect, resize and resize-back invalidation. Missing controls produce explicit skips; record skipped hardware coverage instead of claiming full conformance. Already-supported media/power operations are not executed by the unsupported-operation test. Use disposable targets and adapter-specific effect tests. Guarded default CI runs mock and [actual simulator](simulator.md) conformance; missing browser setup fails rather than skipping. Hardware adapters still require separate setup and real evidence.

The mock-specific and runtime tests additionally compare private target state around rejected actions and timeouts before/after effects. They preserve identical public uncertainty despite different private outcomes. [Actual simulator task tests](simulator-tasks.md) independently grade required target milestones and negative examples. [Deterministic fault tests](simulator-faults.md) exercise both ambiguous-action boundaries and private grading against the actual Chromium target. [Journal crash tests](journal.md#crash-validation-and-limits) prove committed intent before input and retained uncertainty/ACKs across actual process death. [Recovery tests](recovery.md) add bounded dispositions and new-plan continuation. Live models and RM10 compatibility remain later issues.
