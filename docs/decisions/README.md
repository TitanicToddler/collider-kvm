# Architecture decisions

These records implement PRO-317 and explain the direction in the [project plan](../project-plan.md). An accepted direction is not a claim that its planned components exist. Each record separates current behavior from later milestones; the [v1 contract](../contracts-v1.md) remains the detailed interface specification.

| Record | Decision | Current versus planned |
| --- | --- | --- |
| [0001: Local runtime and shared control boundary](0001-local-runtime-and-control.md) | Explicit asyncio state machine + SQLite; one local executor per target; one model provider; stdio MCP through one controlled runtime. | Ephemeral/durable steps, SQLite checkpoints/budgets and local ownership exist. Native ownership, bounded offline recovery, job loop and legacy MCP exist; live connection/activation remains D3/D4 work. |
| [0002: Action evidence and recovery uncertainty](0002-action-evidence-and-recovery.md) | Consume references before target I/O; echo action correlation; preserve interrupted-action uncertainty and reconcile before unsafe repetition. | V1 mock/runtime behavior is implemented. Durable recovery and bounded job continuation exist; exactly-once device effects are not promised. |
| [0003: Original adapter behind the shared backend contract](0003-upstream-and-adapter-boundary.md) | Original adapter behind `Backend` initially; compare an existing MCP-server wrapper and record immutable upstream licenses before any reuse. | Original mock and local browser simulator are implemented. RM10 adapter/integration evidence is M5. No upstream implementation copied. |
| [0004: Linux-first scope and private evidence](0004-scope-and-private-evidence.md) | Linux provisioning first; optional media/power; separate mock/simulator/device evidence; credentials, retention and destructive-action approval boundaries. | Ignore rules, independent mock grading and four simulator task graders exist. Runtime host controls exist; human-authenticating operator transport, recording/redaction/retention automation and hardware validation remain planned. |

The [pending-decision ledger](../pending-decisions.md) records defaults and triggers for user input. Continue reversible engineering within the plan; do not invent provider spending, publication, purchase, or disk-erasure authorization.

When a decision changes, add a superseding record and link both directions. Update implementation-status statements when the relevant milestone provides evidence. Do not rewrite a planned capability as verified because an upstream project describes it or a mock test passes.
