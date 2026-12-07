# Collider KVM

**Resumable, token-efficient AI agent control and reproducible evaluation for hardware IP-KVMs (GL.iNet GL-RM10).**

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

Collider KVM gives coding and computer-use agents reliable, crash-resumable eyes and hands on bare-metal hardware — **BIOS/UEFI setup screens, bootloaders, OS installers, and lock screens** where SSH or in-guest agents cannot run.

### What Collider KVM Can Do
- **Hybrid Local-OCR + Vision Control (MCP):** Runs local CPU RapidOCR, dirty-region pixel-diffing, and auto-ROI JPEG crops on the host so LLM agents click text, verify UI transitions, and batch multi-step macros with far fewer vision tokens.
- **Crash-Resumable Write-Ahead SQLite WAL Gate:** Every physical HID action is persisted as `in_flight` *before* touching the wire. If the controller dies (`SIGKILL`) or a network drop leaves an ambiguous outcome, an atomic `BEGIN IMMEDIATE` gate blocks blind replay until the operator or agent inspects the screen and calls `reconcile_action()`.
- **Bare-Metal UEFI BIOS & Reboot Automation:** Navigates bare-metal UEFI BIOS menus, tracks OS-initiated reboots across HDMI resolution switches (`1920×1080` → `2560×1440` POST → `1920×1080` login), and enforces backend-level key blocklists (`COLLIDER_RM10_BLOCKED_KEYS=F10`) and read-only mode (`COLLIDER_RM10_READ_ONLY=1`).
- **Offline Reproducible Evaluation Harness:** Includes a deterministic Playwright/Chromium stateful simulator, private task graders, and a paired cold-restart vs. durable-recovery benchmark suite with sockets blocked.

---

## Live Hardware Benchmark Report (GL.iNet GL-RM10)

### 1. Post-Hardening N=3 Matched-Config Head-to-Head (Ubuntu Linux & Windows 11)

Measured on physical **GL.iNet Comet Pro (GL-RM10, `V1.10.3 release1`)** with verified TLS and header-only auth, holding runner (`codex`), model (`gpt-6-luna`), and effort (`low`) identical across **N=3 repeats per cell**:

![Post-Hardening N=3 Head-to-Head Benchmark](docs/assets/benchmark-n3-head-to-head.svg)

| Target & Task (N=3 per arm) | Arm | Pass Rate | Median Wall (min–max) | Median Gross Tokens (min–max) | Tool Calls | Notes |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **Ubuntu `1920×1080`** · `linux_terminal` | **`collider-vision`** | **3/3** | **25.6s** (23.3–26.3s) | **171,155** (169K–215K) | **5–6** | Fastest & tightest variance; 1 minor vision digit misread (`7.0.8` vs `7.0.0`) on Trial 1 |
| **Ubuntu `1920×1080`** · `linux_terminal` | **`collider-full`** | **3/3** | **29.7s** (29.0–40.8s) | **213,664** (190K–240K) | **6–8** | **100% exact kernel string** (`7.0.0-38-generic`) across all 3 trials + SQLite WAL gate |
| **Ubuntu `1920×1080`** · `linux_terminal` | `comet-kvm-plugin` | **3/3** | 34.4s (27.9–58.7s) | 221,603 (213K–745K) | 8–22 | Slowest median + **745K-token / 22-call tail spike** on Trial 3 |
| **Windows 11 `2560×1440`** · `notepad` | **`collider-full`** | **3/3** | 33.8s (32.1–41.6s) | **249,944** (**-21.1%**) | **9–10** | 100% pass; 227K–307K range |
| **Windows 11 `2560×1440`** · `notepad` | `comet-kvm-plugin` | **3/3** | **33.7s** (33.7–36.3s) | 316,759 (303K–336K) | 11 | Baseline |
| **Windows 11 `2560×1440`** · `settings_about` | **`collider-full`** | **3/3** | **33.8s (-59.0%)** (28.6–35.9s) | **195,436 (-85.2%)** (170K–255K) | **6–9** | 100% pass on strict `windows_edition` + `settings_closed` check |
| **Windows 11 `2560×1440`** · `settings_about` | `comet-kvm-plugin` | 1/3 | 82.4s (71.8–97.8s) | 1,318,028 (922K–1.43M) | 26–35 | Failed 2/3 on `windows_edition` extraction |

**Combined N=3 post-hardening pass rate across all 9 matched trials:** **`collider-full` 9/9 (100%)** vs. **`comet-kvm-plugin` 7/9 (77.8%)**.

---

### 2. Matched 4-Way MCP Comparison & 4-Mode Observation Ablation

![4-Way Comparison and Observation Ablation](docs/assets/benchmark-ablation-and-4way.svg)

#### A. Matched-Config 4-Way Comparison (`gpt-6.1-terra`, reasoning effort `high`, N=1 per task)

Holding runner (`codex`), model (`gpt-6.1-terra`), and reasoning effort (`high`) identical across all four MCP servers on Windows 11 (`2560×1440`):

| MCP Server | Pass Rate | `observe` (s / tok) | `notepad` (s / tok) | `settings_about` (s / tok) | Combined Time | Combined Gross Tokens* | Tool Calls | Durable Journal |
| :--- | :---: | :---: | :---: | :---: | ---: | ---: | ---: | :---: |
| **Collider KVM (`collider-full`)** | **3/3** | 10.7s / **55,436** | **20.9s** / **124,157** | 55.4s / 433,657 | **87.0s (-3.2%)** | **613,250 (-35.4%)** | 20 | **Yes (SQLite WAL)** |
| `GlassOnTin/glkvm-mcp` | **3/3** | **9.8s** / 74,042 | 39.6s / 348,703 | 41.6s / **297,909** | 91.0s (+1.2%) | 720,654 (-24.1%) | **19** | No |
| `AVGVSTVS96/comet-kvm-plugin` | **3/3** | 11.5s / 84,108 | 39.6s / 451,020 | **38.8s** / 413,833 | 89.9s (baseline) | 948,961 (baseline) | 35 | No |
| `DustinTrap/kvm-pilot` | 1/3† | 10.4s / 80,050 | FAIL† | FAIL† | — | — | — | No |

#### B. Controlled 4-Mode Internal Observation Ablation (`gpt-6-luna` / `low`, N=1 per task)

Holding the RM10 backend, SQLite WAL journal, target state, and model constant while ablating `COLLIDER_RM10_PROFILE=vision|ocr|hybrid|full`:

| Profile | Pass Rate | `observe` (s / tok) | `notepad` (s / tok / calls) | `settings_about` (s / tok / calls) | Combined Time | Combined Tokens | Isolated Architectural Effect |
| :--- | :---: | :---: | :---: | :---: | ---: | ---: | :--- |
| `collider-vision` | 2/3 | 8.9s / **54,433** | 32.4s / 279,192 / 10 | FAIL (66.3s / 1,061K) | — | — | Vision-only baseline (with `scale_to_native` fix): passed `observe` + `notepad`, failed strict `settings_about` without OCR/`click_text` |
| `collider-ocr` | **3/3** | **7.7s** / 55,236 | 23.8s / 158,381 / 6 | 43.9s / **346,535** / 14 | 75.4s | 560,152 | Local OCR + `click_text` lifted pass rate to 100% and cut Settings tokens **-43.2%** |
| `collider-hybrid` | **3/3** | 8.1s / 60,202 | 29.8s / 211,792 / 9 | 45.1s / 393,405 / 11 | 83.0s | 665,399 | *Honest negative result:* diff-only responses without macros triggered extra `observe()` calls |
| **`collider-full`** | **3/3** | 7.9s / 57,066 | **23.4s** / **123,936** / **4** | 43.5s / 349,940 / 12 | **74.8s** | **530,942** | Adding bounded `run_steps` macros achieved lowest combined time & tokens (**-21.7%** on `notepad` vs `ocr`) |

#### C. Cross-Model & Lower-Effort Exploration on Collider KVM (N=1 per task)

| Model / Effort / Runner | Pass Rate | `observe` (s / tok) | `notepad` (s / tok) | `settings_about` (s / tok) | Combined Time | Combined Gross Tokens* | Exact Tool Calls |
| :--- | :---: | :---: | :---: | :---: | ---: | ---: | ---: |
| `Gemini 4 Neon` / `low` (`agy`) | **3/3** | 17.7s / **32,283** | 61.1s / 151,578 | 69.7s / **162,269** | 148.5s | **346,130** | —‡ |
| `gpt-6.1-terra` / `low` (`codex`) | **3/3** | 10.1s / 58,943 | 24.2s / 145,704 | **39.1s** / 253,991 | **73.4s** | 458,638 | **15** |
| `gpt-6-luna` / `low` (`codex`) | **3/3** | 10.5s / 47,185 | 18.8s / **122,266** | 44.9s / 289,240 | 74.2s | 458,691 | 16 |
| `gpt-5.6-luna` / `low` (`codex`) | **3/3** | 10.1s / 51,943 | 37.7s / 188,941 | 53.0s / 222,434 | 100.8s | 463,318 | 17 |
| `Claude Sonnet` / `low` (`claude`) | **3/3** | **6.8s** / 68,231 | **17.2s** / 148,575 | 59.2s / 673,082 | 83.2s | 889,888 | —‡ |
| `Claude Haiku` (`claude`) | 2/3 | 7.4s / 71,338 | FAIL (25.5s) | 122.7s / 1,658,092 | — | — | —‡ |

*\*Gross tokens normalize all three CLIs identically (`uncached_input + cached_input + output`). For `agy` (`Gemini 4 Neon Low`), uncached + output alone was 93,324 tokens across all 3 tasks (252,806 cache reads).*
*†`kvm-pilot` passed read-only `observe` cleanly, then refused headless HID writes because its MCP server requires interactive elicitation / standing consent even with `KVM_PILOT_MCP_ALLOW_HID=1`, `KVM_PILOT_MCP_ALLOW_CONSENT_OFF=1`, and `confirm=true`.*
*‡`claude --output-format json` and `agy --output-format json` report turn counts rather than exact per-turn tool-call counts, so exact tool calls are reported only for `codex`.*
*Methodology note: Section 1 reports post-hardening N=3 medians; Section 2 reports N=1 exploratory comparisons whose single-trial deltas are indicative rather than statistically significant. Automated pass/fail in `scripts/benchmark_external_mcps.py` grades the agent's returned JSON schema and per-trial random token, while all live hardware sessions reported here were also operator-observed on the physical target.*

---

## Bare-Metal UEFI BIOS & Live `SIGKILL` Crash-Recovery

Validated non-destructively on a bare-metal Linux machine (**ASUS ROG STRIX B360-I GAMING**, BIOS `3202`, Intel i5-8400, 16 GB DDR4) over physical GL-RM10 HDMI + USB HID — with **zero OS or in-guest agent running**:

### 1. Live Physical `SIGKILL` Recovery (`scripts/rm10_live_fault_recovery.py`)
- Preflight verifies the target starts in UEFI EZ Mode.
- Worker process records `in_flight` intent for `F7` (EZ Mode ↔ Advanced Mode) in SQLite WAL, sends `F7` to the physical ASUS ROG BIOS, and is killed immediately with **`SIGKILL` (`exit -9`)** before recording acknowledgement.
- A fresh recovery process reopens the SQLite WAL journal, confirms `RM10Controller` blocks replay (`blocked_by_unresolved_journal=True`), verifies via live OCR that **`advanced_mode` is already active**, resolves the orphaned row via `reconcile_action()` without replaying `F7`, and cleanly restores `ez_mode` (**PASS**).

### 2. Bare-Metal UEFI BIOS Benchmarks (`gpt-6-luna` / `low`, N=1 per task)

| Task (Environment) | Arm | Result | Wall (s) | Calls | Total Tokens | Notes |
| :--- | :--- | :---: | ---: | ---: | ---: | :--- |
| `bios_audit` *(ASUS ROG UEFI)* | **`collider-full`** | **PASS** | 21.3s | **4** | **132,265** | **-30.8% tokens & 25.0% faster** than `comet` |
| `bios_audit` *(ASUS ROG UEFI)* | **`collider-vision`** | **PASS** | **19.2s** | 5 | 148,777 | -22.2% tokens vs `comet` |
| `bios_audit` *(ASUS ROG UEFI)* | `comet-kvm-plugin` | **PASS** | 28.4s | 6 | 191,237 | Baseline |
| `bios_deep_nav` *(Boot → Tool → SPD → EZ)* | **`collider-full`** | **PASS** | **33.9s** | **8** | **232,436** | **Only arm to pass**; read Boot(3), Tool(4), SPD `Corsair`, restored EZ Mode |
| `bios_deep_nav` *(Boot → Tool → SPD → EZ)* | `collider-vision` | FAIL | 59.5s | 30 | 557,576 | Missed UEFI tab clicks, thrashed keys, accidentally exited BIOS |

### 3. Live OS-Initiated Reboot & Resolution-Transition Probe (`scripts/rm10_reboot_probe.py`)
- Dispatched `systemctl reboot` over GL-RM10 USB HID on Ubuntu and polled continuously across the full boot cycle:
  - **`0.0s`** (`1920×1080` Ubuntu) → **`4.6s`** (`2560×1440` ASUS ROG POST) → **`25.8s`** (`1920×1080` Ubuntu boot) → **`29.8s`** (`1920×1080` Ubuntu login screen).
  - **Result:** **30.09s full boot tracked with `0` HTTP/capture errors**, clean `active_rect` updates across both resolution switches, and **22 consecutive identical frames** (~12.8s during early kernel boot) explicitly detected.

---

## Architecture

```mermaid
flowchart LR
    Agent["LLM Agent / MCP Client"] <-->|"stdio MCP (8–14 tools by profile)"| MCP["RM10 Hybrid MCP Server"]
    MCP <-->|"Atomic WAL Gate + Live-Owner Fencing"| Journal[("SQLite WAL Journal")]
    MCP -->|"Local CPU OCR / Diff / Crop"| OCR["Vision Engine (RapidOCR + Pillow)"]
    MCP <-->|"Typed Backend + PolicyError Guard"| Backend["RM10Backend (HTTPS + Verified TLS)"]
    Backend <-->|"Header Auth Snapshots & USB HID"| KVM["GL.iNet GL-RM10 IP-KVM"]
    KVM <-->|"HDMI + USB HID"| Target["Bare-Metal Target"]
```

### Core Packages (`src/collider_kvm/`)

| Package | Responsibility |
| :--- | :--- |
| `collider_kvm.contracts` | Versioned Pydantic v2 observations, pixel-center geometry, actions, acknowledgements, capabilities, and `Backend` protocol |
| `collider_kvm.backends` | Original GL-RM10 HTTPS/TLS hardware adapter (`rm10.py`), deterministic mock, and Playwright browser simulator |
| `collider_kvm.vision` | Local CPU RapidOCR element extraction, structured frame diffing, strict/opt-in-fuzzy text targeting, and JPEG ROI cropping (`ocr.py`) |
| `collider_kvm.interfaces` | Hybrid GL-RM10 stdio MCP server (`rm10_mcp.py`, 8–14 tools across `vision`/`ocr`/`hybrid`/`full` profiles + `read_only` mode), local runtime CLI, and legacy job-control bridge |
| `collider_kvm.journal` | Durable SQLite WAL intent checkpoints, cumulative budgets, target ownership, and crash recovery |
| `collider_kvm.runtime` | Bounded execution, observation-driven reconciliation, and operator takeover |
| `collider_kvm.simulator` | Offline HTML/Chromium stateful simulator, 4 tasks with private graders, and deterministic fault injection |
| `collider_kvm.evaluation` | Paired cold-restart vs. resumable benchmark runner and static JSON/HTML report generator |

---

## Quickstart

### 1. Run the Offline Simulator, Recovery Demo & Full Test Suite (No Hardware Required)

Requires **Python 3.12** and **uv 0.13.4** (`curl -LsSf https://astral.sh/uv/0.13.4/install.sh | sh`):

```sh
git clone https://github.com/TitanicToddler/collider-kvm.git
cd collider-kvm
uv sync --locked --extra rm10
uv run --locked --offline python -m playwright install --only-shell chromium
uv run --locked --offline --extra rm10 python scripts/rm10_recovery_demo.py
uv run --locked --offline --extra rm10 pytest
```

### 2. Connect to a Physical GL.iNet GL-RM10 via MCP

Store your RM10 admin password in macOS Keychain (never in source control or plaintext configs):

```sh
security add-generic-password -U -s collider-kvm-rm10 -a admin -w
```

Run the stdio MCP server with verified TLS (set `COLLIDER_RM10_BLOCKED_KEYS=F10` to block BIOS Save & Exit, or `COLLIDER_RM10_READ_ONLY=1` for strictly read-only observation):

```sh
COLLIDER_RM10_HOST=<rm10-ip-or-hostname> \
COLLIDER_RM10_USER=admin \
COLLIDER_RM10_PASSWORD="$(security find-generic-password -s collider-kvm-rm10 -a admin -w)" \
COLLIDER_RM10_CA_FILE=/path/to/rm10-ca.crt \
uv run --locked --extra rm10 collider-kvm-rm10-mcp
```

### 3. Reproduce the RM10 Benchmark

Collider's own arms (`collider`, `collider-vision`, `collider-ocr`, `collider-hybrid`, `collider-full`) run directly from this repository. To include third-party comparison arms (`comet`, `glassontin`, `kvm-pilot`), clone and install their virtualenvs under gitignored `runs/external-repos/`:

```sh
uv run --locked --extra rm10 python scripts/benchmark_external_mcps.py \
  --host <rm10-ip-or-hostname> \
  --ca-file /path/to/rm10-ca.crt \
  --arms collider-vision collider-ocr collider-hybrid collider-full \
  --tasks observe notepad settings_about \
  --model gpt-6-luna --effort low --repeats 3
```

---

## CI & Quality Checks

```sh
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
uv run --locked --offline --extra rm10 mypy
uv run --locked --offline --extra rm10 pytest
```

All offline unit tests run with `pytest-socket` blocking IPv4/IPv6 network access (`RM10Backend` is tested offline via `httpx.MockTransport`).

---

## License

Licensed under the [Apache License, Version 2.0](LICENSE).

## Documentation & Design Records

- [MVP, architecture, tech stack, and evaluation plan](docs/project-plan.md)
- [Milestone backlog and acceptance criteria](docs/backlog.md)
- [Version 1.0 contracts and adapter test interface](docs/contracts-v1.md)
- [Stateful simulator setup, controls, and evidence](docs/simulator.md)
- [Four simulator tasks, variants, and independent grading](docs/simulator-tasks.md)
- [Durable journal, budgets, ownership, and crash evidence](docs/journal.md)
- [Observation-driven recovery, dispositions, limits, and restart demo](docs/recovery.md)
- [Architecture decisions and upstream license boundaries](docs/decisions/README.md)
- [Pending user decisions and provisional defaults](docs/pending-decisions.md)
