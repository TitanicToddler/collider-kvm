# ADR 0004: Linux-first scope and private operational evidence

Date: 2026-10-22. Status: accepted direction; operational controls below remain planned unless marked current.

## Context

The [project plan](../project-plan.md) separates software evidence (M1–M4) from device validation (M5–M6). Provisioning can erase a disk, while screenshots, traces, and journals can contain credentials or personal data. A private repository and ignore rules help prevent accidental commits; they do not implement access control, redaction, or retention.

## Decision

Start physical provisioning with one Linux distribution, one GL.iNet GL-RM10, and an operator-selected spare target/disposable disk. Windows, macOS, fleet control, and other vendors remain later work. Complete the software purchase gate before hardware work. Purchase, spare-target selection, installation media, and disk selection are [pending user decisions](../pending-decisions.md); this ADR authorizes no purchase or device operation.

Treat media and power as optional, separately discovered capabilities. A powered-on target is the initial assumption. Establish actual firmware/API, media attach/boot behavior, and any power accessory before promising a workflow. Unsupported operations retain the [typed v1 rejection](../contracts-v1.md#proposals-actions-and-acknowledgements). A simulator result cannot establish RM10 compatibility. Label each result mock, simulated, or physical; physical results record exact firmware, target, procedure, and skipped coverage.

Require an explicit operator checkpoint before disk erasure. Trusted task/executor policy must identify approval-gated destructive phases rather than relying solely on the model's self-reported risk. Hold input in such a phase until scoped approval exists; an unknown phase, target, or disk identity must pause safely. The future executor must present the target and disk identity, destructive operation, and scope of data loss; record approval against that target/operation. Reconfirm if target/disk identity changes or cannot be established after interruption. A goal, model risk label, on-screen instruction, or prior unrelated approval cannot substitute for this checkpoint.

Operator approval and resolution of consequential ambiguity must use the [trusted operator channel](0001-local-runtime-and-control.md#decision), distinct from model output and agent-facing tools. A generic MCP/agent resume cannot grant approval or clear an approval-required/operator-review pause; invoking an interactive CLI alone does not establish human identity. Pause on unresolved consequential outcomes. PRO-323 supplies exact host approvals and input/control gates. PRO-324 [job interfaces](../agent-control.md) preserve them and cannot clear operator-required gates. Real provisioning and its operator transport remain PRO-331 work; offline controls do not authorize a disk operation.

Use private local `runs/` or `artifacts/` storage outside tracked source. For future run capture:

- Collect the minimum evidence needed; suppress secret entry and redact configured sensitive regions before persistence. If safe capture is unavailable, omit it and record the evidence gap.
- Keep raw captures, traces, journal files/sidecars, and failed attempts together through grading and report review. Before each capture campaign, record its retention/review date and storage/access scope; do not silently accumulate indefinite recordings. After review, manually remove unnecessary raw data and keep only reviewed evidence and non-secret reproducibility metadata for the agreed retention period. No automatic recorder, redactor, or deletion job exists today.
- Keep credentials in local environment/secret storage outside Git, task manifests, prompts, logs, artifact references, and command-line arguments. Do not retain credential-entry frames. Review artifacts for secrets before any sharing; raw artifacts are private by default.

Keep the repository private. Selecting a repository license, approving source publication, and approving any sanitized evidence publication are separate user decisions. Do not infer permission from portfolio plans or an upstream license.

## Consequences and current evidence

Local private storage and manual review are simpler than adding a cloud artifact service now; they require an explicit review/pruning step during future experiments. Current mock/browser smokes use in-memory PNGs; [four simulator tasks](../simulator-tasks.md) have private independent milestone grading and scripted HID checks. [Ignore rules](../../.gitignore) and [ignore regressions](../../tests/test_gitignore.py) cover credentials, captures, journals, and run directories, with a curated `docs/assets/` exception; they do not make an unsafe file safe to force-add. Runtime host approval/control gates are implemented; no hardware provisioning, human-authenticating operator transport, redaction, or automated artifact lifecycle is claimed implemented.
