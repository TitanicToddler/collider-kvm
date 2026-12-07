# ADR 0003: Original adapter behind the shared backend contract

Date: 2026-10-22. Status: accepted initial approach; no hardware adapter or upstream integration implemented.

## Context and alternatives

Existing GLKVM MCP servers are useful connectivity references, but Collider KVM's question is whether controlled actions, interruptions, and independent task grading support resumability. An MCP tool surface alone does not establish the [v1 observation/action guarantees](../contracts-v1.md).

| Approach | Benefit | Cost and required evidence |
| --- | --- | --- |
| Connect to an existing GLKVM MCP server through a backend wrapper | Can evaluate an existing tool surface without importing its implementation into this repository. | Adds another process/protocol boundary. The wrapper must establish image provenance/geometry, generation changes, capabilities, pre-I/O rejection, reference consumption, and ambiguous-action behavior; missing evidence stays unknown. Check tool/version stability and actual device/firmware behavior. Never expose a raw upstream tool path that bypasses the executor. |
| Write an original device adapter implementing `Backend` | Keeps transport mapping and uncertainty semantics directly behind the same seam used by mocks and the planned simulator. | Requires verified endpoint/auth/video/HID/media work and ongoing device tests; costs more initial implementation effort. Passing a mock or simulator suite cannot substitute for those tests. |

## Decision

Start with original implementation behind [the backend protocol](../../src/collider_kvm/contracts/backend.py), now used by the mock and [local browser simulator](../simulator.md). At M5, implement only independently verified RM10 operations after preflight establishes the actual firmware/API. Keep coordinate conversion in the adapter and executor policy above it. Do not assume PiKVM compatibility or upstream support for the RM10.

Keep an existing MCP server as a later evaluation option if it can satisfy the same contract and tests. A separate process is an architectural choice, not proof of license compatibility, safety, or device behavior. Neither option permits bypassing the ownership/journal/approval boundary in [ADR 0001](0001-local-runtime-and-control.md).

Future wrappers and agent-facing MCP surfaces may expose only public task/observation data, constrained KVM actions, and job controls. Even through the executor, agents must not receive SSH, BMC, or other non-KVM target channels, fixture DOM/state, oracle references/answers, or harness fault controls. Optional OCR remains permitted if evaluation justifies it, when derived only from permitted images, bounded and validated, and treated as untrusted data; it confers no private-state access or approval authority.

This issue does not adopt, copy, vendor, install, or run the compared upstream GLKVM/KVM server implementations. This restriction does not add an approval gate for ordinary declared and pinned project dependencies, such as Playwright for authorized simulator work. Read primary sources as references; write original implementation initially. Before later upstream server evaluation or adoption, record an architecture and license-scope decision consistent with [D1](../pending-decisions.md). Before any future source reuse, record exact revision/files, attribution and notices, intended use/distribution, and a reviewed license/reuse decision there. Source reuse, repository license selection, and publication remain distinct pending decisions.

## Immutable upstream license evidence

Verified 2026-10-22 from actual repository files at these commits, not badges or default-branch license labels:

| Reference and pinned commit | License declaration and primary evidence | Recorded scope/notice boundary |
| --- | --- | --- |
| `kennypeh85/glkvm-mcp` — `b5102d024a33b277d30f9d29ae3f722eed8b53f4` | Root [LICENSE](https://github.com/kennypeh85/glkvm-mcp/blob/b5102d024a33b277d30f9d29ae3f722eed8b53f4/LICENSE) declares MIT; [pyproject.toml](https://github.com/kennypeh85/glkvm-mcp/blob/b5102d024a33b277d30f9d29ae3f722eed8b53f4/pyproject.toml) points to that file. | Copyright attributed to Kenny Peh, 2026. The license includes copyright/permission notice retention. |
| `GlassOnTin/glkvm-mcp` — `5428b802cf7e906cc2eb43d2c26ea591438ba959` | Root [LICENSE](https://github.com/GlassOnTin/glkvm-mcp/blob/5428b802cf7e906cc2eb43d2c26ea591438ba959/LICENSE) contains GNU Affero GPL version 3; [pyproject.toml](https://github.com/GlassOnTin/glkvm-mcp/blob/5428b802cf7e906cc2eb43d2c26ea591438ba959/pyproject.toml) explicitly declares **AGPL-3.0-or-later**. | The “or later” identifier comes from project metadata, not an inference from the generic license document. Do not treat this repository as MIT because another GLKVM server is MIT. |
| `DustinTrap/kvm-pilot` — `ecb47886d5e180135b2878934ae3ab7435e7c169` | Root [LICENSE](https://github.com/DustinTrap/kvm-pilot/blob/ecb47886d5e180135b2878934ae3ab7435e7c169/LICENSE) contains Apache License 2.0; [pyproject.toml](https://github.com/DustinTrap/kvm-pilot/blob/ecb47886d5e180135b2878934ae3ab7435e7c169/pyproject.toml) declares **Apache-2.0** and lists LICENSE and NOTICE. | [NOTICE](https://github.com/DustinTrap/kvm-pilot/blob/ecb47886d5e180135b2878934ae3ab7435e7c169/NOTICE) attributes contributors, distinguishes communication from redistribution of device software, and records vendor/model marks and non-endorsement. It is not an RM10 compatibility result for Collider KVM. |

This inventory records those revisions' declarations, not a complete dependency audit or a legal conclusion about a future combined work. Dependencies, device firmware, assets, and any subsequently selected source files need their own review. These declarations do not select Collider KVM's repository license or constitute user approval to publish its source or artifacts.
