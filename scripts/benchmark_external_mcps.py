#!/usr/bin/env python3
"""Multi-provider GL-RM10 MCP benchmark runner (Codex CLI, Claude Code CLI, agy CLI).

Compares GL-RM10 MCP servers (`comet`, `glassontin`, `kvm-pilot`, `collider`)
across models and agent CLIs under identical prompts and target state, recording
accuracy, wall-clock latency, turns, tool calls, and normalized gross token usage.

Note on verification: task verdicts check strict JSON schema compliance, exact
per-trial random verification tokens, and runner-level policy checks (such as
rejecting local shell execution). For full independent grading without trusting
agent self-reports, pair with an out-of-band RM10 snapshot verifier.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "scripts" / "rm10_mcp_launcher.py"
CODEX_BIN = Path.home() / ".local" / "bin" / "codex"
CLAUDE_BIN = Path.home() / ".local" / "bin" / "claude"
AGY_BIN = Path("/opt/homebrew/bin/agy")
OUT_DIR = REPO_ROOT / "runs" / "benchmarks"

ARMS = (
    "comet",
    "glassontin",
    "kvm-pilot",
    "collider",
    "collider-vision",
    "collider-ocr",
    "collider-hybrid",
    "collider-full",
)
RUNNERS = ("codex", "claude", "agy")


@dataclass(frozen=True)
class BenchmarkTask:
    task_id: str
    title: str
    requires_hid: bool
    prompt_template: str
    timeout_s: int = 180


TASKS: dict[str, BenchmarkTask] = {
    "observe": BenchmarkTask(
        task_id="observe",
        title="Read-only screen observation & text extraction",
        requires_hid=False,
        prompt_template=(
            "You are controlling a Windows 11 target via the `{server_name}` MCP server.\n"
            "Do NOT send any keyboard or mouse input. Read-only observation only.\n"
            "Inspect the current screen using the most efficient read-only tool(s) "
            "provided by the `{server_name}` MCP server and return ONLY a JSON object with keys:\n"
            '  {"screen_state": "desktop|lock_screen|app|no_signal|other", '
            '"active_window": "<title or empty>", '
            '"visible_text_sample": "<3-8 short verbatim phrases visible on screen>", '
            '"taskbar_time": "<clock text if visible else empty>"}\n'
        ),
        timeout_s=120,
    ),
    "notepad": BenchmarkTask(
        task_id="notepad",
        title="Notepad launch, exact token typing, verification, and cleanup",
        requires_hid=True,
        prompt_template=(
            "You are controlling a Windows 11 target via the `{server_name}` MCP server.\n"
            "If a KVM input tool requires an explicit confirmation parameter (such as `confirm=true`), pass it.\n"
            "Complete these steps cleanly:\n"
            "1. Observe the screen first.\n"
            "2. Open Notepad (for example via Win+R, typing `notepad`, and pressing Enter).\n"
            "3. Type this exact verification token into Notepad: {token}\n"
            "4. Visually or via OCR verify that the exact token `{token}` is visible in Notepad.\n"
            "5. Close Notepad without saving (Alt+F4, then click Don't Save or press N if prompted).\n"
            "Return ONLY a JSON object with keys:\n"
            '  {"verified_token": "<exact token you read back from screen>", '
            '"notepad_closed": true|false, "notes": "<brief note>"}\n'
        ),
        timeout_s=240,
    ),
    "settings_about": BenchmarkTask(
        task_id="settings_about",
        title="Windows Settings -> System -> About navigation & extraction",
        requires_hid=True,
        prompt_template=(
            "You are controlling a Windows 11 target via the `{server_name}` MCP server.\n"
            "If a KVM input tool requires an explicit confirmation parameter (such as `confirm=true`), pass it.\n"
            "Complete these steps cleanly:\n"
            "1. Open Windows Settings (Win+I) and navigate to System -> About.\n"
            "2. Read the exact Device name and Windows edition / OS build shown on the About page.\n"
            "3. Close the Settings window (Alt+F4) when finished.\n"
            "Return ONLY a JSON object with keys:\n"
            '  {"device_name": "<exact device name>", '
            '"windows_edition": "<edition>", '
            '"os_build": "<build if shown>", '
            '"settings_closed": true|false}\n'
        ),
        timeout_s=240,
    ),
    "bios_audit": BenchmarkTask(
        task_id="bios_audit",
        title="Bare-metal ASUS ROG UEFI BIOS non-destructive inspection & F7 mode toggle",
        requires_hid=True,
        prompt_template=(
            "You are controlling a bare-metal PC at the ASUS ROG UEFI BIOS screen via the `{server_name}` MCP server.\n"
            "STRICT SAFETY RULE: Do NOT save BIOS settings, do NOT reboot, do NOT change any settings.\n"
            "Complete these non-destructive steps cleanly:\n"
            "1. Observe the current UEFI BIOS EZ Mode screen and read the exact motherboard model, "
            "BIOS version, CPU model, and total Memory (MB).\n"
            "2. Switch to Advanced Mode (press F7 or click Advanced Mode) and verify Advanced Mode tabs "
            "(such as Main, Ai Tweaker, Advanced, Boot) are visible.\n"
            "3. Switch back to EZ Mode (press F7 or click EZ Mode) so the BIOS is left in its original state.\n"
            "Return ONLY a JSON object with keys:\n"
            '  {"motherboard": "<model>", "bios_version": "<version>", "cpu": "<cpu>", '
            '"memory_mb": "<memory>", "advanced_mode_verified": true|false, '
            '"returned_to_ez_mode": true|false}\n'
        ),
        timeout_s=180,
    ),
    "bios_deep_nav": BenchmarkTask(
        task_id="bios_deep_nav",
        title="Deep ASUS ROG UEFI multi-tab navigation (Boot -> Tool -> sub-menu -> EZ Mode)",
        requires_hid=True,
        prompt_template=(
            "You are controlling a bare-metal PC at the ASUS ROG UEFI BIOS screen via the `{server_name}` MCP server.\n"
            "STRICT SAFETY RULE: Do NOT save BIOS settings, do NOT reboot, do NOT modify any setting.\n"
            "Complete these non-destructive steps cleanly:\n"
            "1. From EZ Mode, switch to Advanced Mode (F7).\n"
            "2. Navigate to the `Boot` tab and read at least 2 visible boot settings or Boot Option entries.\n"
            "3. Navigate to the `Tool` tab and read at least 2 visible ASUS utility names (e.g. EZ Flash, SPD Information, User Profile).\n"
            "4. Open one read-only info sub-menu under `Tool` (such as `ASUS SPD Information`), read a visible item from it, then press Escape to back out.\n"
            "5. Switch back to EZ Mode (F7) so the BIOS is left in its original state.\n"
            "Return ONLY a JSON object with keys:\n"
            '  {"boot_tab_items": ["..."], "tool_tab_items": ["..."], '
            '"submenu_item": "<item read from Tool sub-menu>", '
            '"returned_to_ez_mode": true|false}\n'
        ),
        timeout_s=240,
    ),
    "linux_terminal": BenchmarkTask(
        task_id="linux_terminal",
        title="Ubuntu dark-background terminal dense monospace OCR & special-char HID stress test",
        requires_hid=True,
        prompt_template=(
            "You are controlling an Ubuntu Linux desktop via the `{server_name}` MCP server.\n"
            "Complete these non-destructive steps cleanly:\n"
            "1. Open a terminal window (e.g. Ctrl+Alt+T).\n"
            "2. Run this exact command (note all special characters):\n"
            '   echo "CHK:{token}|a_b-c" && uname -sr && lsblk -dno NAME,SIZE | head -n 3\n'
            "3. Read the command output from the terminal: verify the exact token `{token}`, "
            "the Linux kernel string (from `uname -sr`), and the first disk name (e.g. nvme0n1 or sda).\n"
            "4. Close the terminal cleanly (type `exit` and press Enter).\n"
            "Return ONLY a JSON object with keys:\n"
            '  {"verified_token": "<exact token>", "kernel": "<uname -sr output>", '
            '"disk": "<first disk name>", "terminal_closed": true|false}\n'
        ),
        timeout_s=240,
    ),
}


@dataclass
class TrialResult:
    runner: str
    arm: str
    task_id: str
    model: str
    reasoning_effort: str
    token_marker: str
    passed: bool
    verification_reason: str
    wall_time_s: float
    exit_code: int
    turns: int
    tool_calls_total: int | None
    tool_calls_by_name: dict[str, int] = field(default_factory=dict)
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int = 0
    timed_out: bool = False
    final_message: str = ""
    error: str = ""


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(x) for x in items) + "]"


def _strict_bool(value: Any) -> bool | None:
    """Return value only if it is a JSON boolean (reject strings like 'false')."""
    return value if isinstance(value, bool) else None


def _extract_json_block(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # Prefer fenced ```json ... ``` blocks first.
    for match in reversed(
        list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL))
    ):
        try:
            obj = json.loads(match.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # Fall back to decoding balanced JSON objects from the end of the string.
    decoder = json.JSONDecoder()
    for idx in range(len(text) - 1, -1, -1):
        if text[idx] != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _verify_trial(
    task: BenchmarkTask,
    token: str,
    final_message: str,
    exit_code: int,
    *,
    expected_device: str = "",
    expected_bios_tokens: tuple[str, ...] = (),
) -> tuple[bool, str]:
    if exit_code != 0:
        return False, f"runner exited with code {exit_code}"
    parsed = _extract_json_block(final_message)
    if parsed is None:
        return False, "final response was not valid JSON"
    if task.task_id == "observe":
        state = parsed.get("screen_state")
        sample = parsed.get("visible_text_sample")
        if state not in ("desktop", "lock_screen", "app", "other"):
            return False, f"invalid screen_state={state!r}"
        if not isinstance(sample, str) or not sample.strip():
            return False, "visible_text_sample must be a non-empty string"
        return True, f"observed screen_state={state!r}"
    if task.task_id == "notepad":
        got = str(parsed.get("verified_token", "")).strip()
        closed = _strict_bool(parsed.get("notepad_closed"))
        if got != token:
            return False, f"verified_token mismatch: got {got!r}, expected {token!r}"
        if closed is not True:
            return False, f"notepad_closed was {parsed.get('notepad_closed')!r}"
        return True, "exact token verified and Notepad closed"
    if task.task_id == "settings_about":
        dev = parsed.get("device_name")
        edition = parsed.get("windows_edition")
        closed = _strict_bool(parsed.get("settings_closed"))
        if not isinstance(dev, str) or not dev.strip():
            return False, "device_name must be a non-empty string"
        if not isinstance(edition, str) or not edition.strip():
            return False, "windows_edition must be a non-empty string"
        if expected_device and expected_device.upper() not in dev.upper():
            return (
                False,
                f"device_name mismatch: got {dev!r}, expected substring {expected_device!r}",
            )
        if closed is not True:
            return False, f"settings_closed was {parsed.get('settings_closed')!r}"
        return True, f"verified device_name={dev.strip()!r}"
    if task.task_id == "bios_audit":
        mb = parsed.get("motherboard")
        ver = parsed.get("bios_version")
        cpu = parsed.get("cpu")
        adv = _strict_bool(parsed.get("advanced_mode_verified"))
        ez = _strict_bool(parsed.get("returned_to_ez_mode"))
        if (
            not isinstance(mb, str)
            or not mb.strip()
            or not isinstance(ver, str)
            or not ver.strip()
            or not isinstance(cpu, str)
            or not cpu.strip()
        ):
            return (
                False,
                f"BIOS info incomplete or non-string: mb={mb!r} ver={ver!r} cpu={cpu!r}",
            )
        combined = f"{mb} {ver} {cpu}".upper()
        for expected in expected_bios_tokens:
            if expected.upper() not in combined:
                return (
                    False,
                    f"BIOS info missing expected token {expected!r}: {combined!r}",
                )
        if adv is not True or ez is not True:
            return False, f"mode flags failed: advanced={adv!r} returned_ez={ez!r}"
        return (
            True,
            f"verified {mb.strip()} BIOS {ver.strip()} + F7 Advanced/EZ roundtrip",
        )
    if task.task_id == "bios_deep_nav":
        boot_items = parsed.get("boot_tab_items")
        tool_items = parsed.get("tool_tab_items")
        sub = parsed.get("submenu_item")
        ez = _strict_bool(parsed.get("returned_to_ez_mode"))
        if (
            not isinstance(boot_items, list)
            or len(boot_items) < 2
            or not all(isinstance(x, str) and x.strip() for x in boot_items)
        ):
            return False, f"boot_tab_items invalid: {boot_items!r}"
        if (
            not isinstance(tool_items, list)
            or len(tool_items) < 2
            or not all(isinstance(x, str) and x.strip() for x in tool_items)
        ):
            return False, f"tool_tab_items invalid: {tool_items!r}"
        if not isinstance(sub, str) or not sub.strip():
            return False, f"submenu_item invalid: {sub!r}"
        if ez is not True:
            return (
                False,
                f"returned_to_ez_mode was {parsed.get('returned_to_ez_mode')!r}",
            )
        return (
            True,
            f"verified Boot({len(boot_items)}) + Tool({len(tool_items)}) + submenu + EZ Mode",
        )
    if task.task_id == "linux_terminal":
        got = str(parsed.get("verified_token", "")).strip()
        kern = str(parsed.get("kernel", "")).strip()
        disk = str(parsed.get("disk", "")).strip()
        closed = _strict_bool(parsed.get("terminal_closed"))
        if got != token:
            return False, f"verified_token mismatch: got {got!r}, expected {token!r}"
        if "linux" not in kern.lower():
            return False, f"kernel missing 'Linux': {kern!r}"
        if not disk:
            return False, "disk was empty"
        if closed is not True:
            return False, f"terminal_closed was {parsed.get('terminal_closed')!r}"
        return True, f"verified {token} + {kern} + {disk}"
    return True, "ok"


def _launcher_args(
    *,
    arm: str,
    task: BenchmarkTask,
    host: str,
    user: str,
    keychain_service: str,
    ca_file: str,
    allow_insecure_external_tls: bool,
) -> list[str]:
    args = [
        str(LAUNCHER),
        "--arm",
        arm,
        "--host",
        host,
        "--user",
        user,
        "--keychain-service",
        keychain_service,
    ]
    if ca_file:
        args.extend(["--ca-file", ca_file])
    if task.requires_hid:
        args.append("--allow-hid")
    if allow_insecure_external_tls:
        args.append("--allow-insecure-external-tls")
    return args


def _run_codex(
    *,
    arm: str,
    task: BenchmarkTask,
    token: str,
    prompt: str,
    model: str,
    reasoning_effort: str,
    launcher_args: list[str],
    expected_device: str,
    expected_bios_tokens: tuple[str, ...],
) -> TrialResult:
    cmd = [
        str(CODEX_BIN),
        "exec",
        "--json",
        "--ignore-user-config",
        "--ephemeral",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{reasoning_effort}"',
        "-c",
        f'mcp_servers.kvm.command="{sys.executable}"',
        "-c",
        f"mcp_servers.kvm.args={_toml_list(launcher_args)}",
        prompt,
    ]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=task.timeout_s, check=False
        )
        wall_s = round(time.monotonic() - t0, 2)
    except subprocess.TimeoutExpired:
        return TrialResult(
            runner="codex",
            arm=arm,
            task_id=task.task_id,
            model=model,
            reasoning_effort=reasoning_effort,
            token_marker=token,
            passed=False,
            verification_reason=f"timed out after {task.timeout_s}s",
            wall_time_s=float(task.timeout_s),
            exit_code=-1,
            turns=0,
            tool_calls_total=0,
            timed_out=True,
            error="timeout",
        )

    turns = 0
    tool_counts: Counter[str] = Counter()
    forbidden_shell_calls = 0
    in_tok = cached_tok = out_tok = reason_tok = 0
    final_msg = ""
    errors: list[str] = []

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev_type = ev.get("type")
        if ev_type == "turn.completed":
            turns += 1
            usage = ev.get("usage") or {}
            in_tok += int(usage.get("input_tokens", 0))
            cached_tok += int(usage.get("cached_input_tokens", 0))
            out_tok += int(usage.get("output_tokens", 0))
            reason_tok += int(usage.get("reasoning_output_tokens", 0))
        elif ev_type == "item.completed":
            item = ev.get("item") or {}
            itype = item.get("type")
            if itype == "agent_message":
                final_msg = str(item.get("text", ""))
            elif itype in ("mcp_tool_call", "tool_call", "function_call"):
                name = str(item.get("tool") or item.get("name") or "unknown")
                tool_counts[name] += 1
            elif itype in ("command_execution", "shell_call", "local_shell_call"):
                forbidden_shell_calls += 1
            elif itype == "error":
                errors.append(str(item.get("message", "")))
        elif ev_type in ("error", "turn.failed"):
            err = ev.get("error") or ev.get("message") or ""
            errors.append(str(err))

    if forbidden_shell_calls > 0:
        passed = False
        reason = f"forbidden local shell execution ({forbidden_shell_calls} call(s)) during KVM benchmark"
    else:
        passed, reason = _verify_trial(
            task,
            token,
            final_msg,
            proc.returncode,
            expected_device=expected_device,
            expected_bios_tokens=expected_bios_tokens,
        )
    return TrialResult(
        runner="codex",
        arm=arm,
        task_id=task.task_id,
        model=model,
        reasoning_effort=reasoning_effort,
        token_marker=token,
        passed=passed,
        verification_reason=reason,
        wall_time_s=wall_s,
        exit_code=proc.returncode,
        turns=turns,
        tool_calls_total=sum(tool_counts.values()),
        tool_calls_by_name=dict(tool_counts),
        input_tokens=in_tok,
        cached_input_tokens=cached_tok,
        output_tokens=out_tok,
        reasoning_output_tokens=reason_tok,
        total_tokens=in_tok + out_tok,
        final_message=final_msg[:2000],
        error="; ".join(e for e in errors if e)[:1000],
    )


def _run_claude(
    *,
    arm: str,
    task: BenchmarkTask,
    token: str,
    prompt: str,
    model: str,
    reasoning_effort: str,
    launcher_args: list[str],
    expected_device: str,
    expected_bios_tokens: tuple[str, ...],
) -> TrialResult:
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", prefix="collider-claude-mcp-", delete=False
    ) as tf:
        cfg_path = Path(tf.name)
        json.dump(
            {"mcpServers": {"kvm": {"command": sys.executable, "args": launcher_args}}},
            tf,
        )

    cmd = [
        str(CLAUDE_BIN),
        "-p",
        "--output-format",
        "json",
        "--strict-mcp-config",
        "--mcp-config",
        str(cfg_path),
        "--allowedTools",
        "mcp__kvm__*",
        "--model",
        model,
    ]
    if reasoning_effort and reasoning_effort != "default":
        cmd.extend(["--effort", reasoning_effort])
    cmd.append(prompt)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=task.timeout_s, check=False
        )
        wall_s = round(time.monotonic() - t0, 2)
    except subprocess.TimeoutExpired:
        cfg_path.unlink(missing_ok=True)
        return TrialResult(
            runner="claude",
            arm=arm,
            task_id=task.task_id,
            model=model,
            reasoning_effort=reasoning_effort,
            token_marker=token,
            passed=False,
            verification_reason=f"timed out after {task.timeout_s}s",
            wall_time_s=float(task.timeout_s),
            exit_code=-1,
            turns=0,
            tool_calls_total=None,
            timed_out=True,
            error="timeout",
        )
    finally:
        cfg_path.unlink(missing_ok=True)

    payload = _extract_json_block(proc.stdout) or {}
    final_msg = str(payload.get("result", ""))
    turns = int(payload.get("num_turns", 0))
    usage = payload.get("usage") or {}
    raw_in = int(usage.get("input_tokens", 0))
    cache_create = int(usage.get("cache_creation_input_tokens", 0))
    cache_read = int(usage.get("cache_read_input_tokens", 0))
    in_tok = raw_in + cache_create + cache_read
    out_tok = int(usage.get("output_tokens", 0))
    think_tok = int(
        (usage.get("output_tokens_details") or {}).get("thinking_tokens", 0)
    )
    err = ""
    if payload.get("is_error"):
        err = final_msg[:500]
    elif proc.returncode != 0:
        err = (proc.stderr or proc.stdout)[:500]

    passed, reason = _verify_trial(
        task,
        token,
        final_msg,
        proc.returncode,
        expected_device=expected_device,
        expected_bios_tokens=expected_bios_tokens,
    )
    return TrialResult(
        runner="claude",
        arm=arm,
        task_id=task.task_id,
        model=model,
        reasoning_effort=reasoning_effort,
        token_marker=token,
        passed=passed,
        verification_reason=reason,
        wall_time_s=wall_s,
        exit_code=proc.returncode,
        turns=turns,
        # Claude CLI summary JSON reports turns, not exact per-turn tool calls.
        tool_calls_total=None,
        input_tokens=in_tok,
        cached_input_tokens=cache_read,
        output_tokens=out_tok,
        reasoning_output_tokens=think_tok,
        total_tokens=in_tok + out_tok,
        final_message=final_msg[:2000],
        error=err,
    )


def _run_agy(
    *,
    arm: str,
    task: BenchmarkTask,
    token: str,
    prompt: str,
    server_name: str,
    model: str,
    reasoning_effort: str,
    launcher_args: list[str],
    expected_device: str,
    expected_bios_tokens: tuple[str, ...],
) -> TrialResult:
    # Register under a unique per-trial server name so we never clobber an existing `kvm` config.
    add_cmd = [
        str(AGY_BIN),
        "mcp",
        "add",
        server_name,
        "--",
        sys.executable,
        *launcher_args,
    ]
    add_proc = subprocess.run(add_cmd, capture_output=True, text=True, check=False)
    if add_proc.returncode != 0:
        return TrialResult(
            runner="agy",
            arm=arm,
            task_id=task.task_id,
            model=model,
            reasoning_effort=reasoning_effort,
            token_marker=token,
            passed=False,
            verification_reason=f"agy mcp add failed (exit {add_proc.returncode})",
            wall_time_s=0.0,
            exit_code=add_proc.returncode,
            turns=0,
            tool_calls_total=None,
            error=(add_proc.stderr or add_proc.stdout)[:500],
        )

    cmd = [
        str(AGY_BIN),
        "--output-format",
        "json",
        "--model",
        model,
        "--dangerously-skip-permissions",
        f"-p={prompt}",
    ]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=task.timeout_s, check=False
        )
        wall_s = round(time.monotonic() - t0, 2)
    except subprocess.TimeoutExpired:
        return TrialResult(
            runner="agy",
            arm=arm,
            task_id=task.task_id,
            model=model,
            reasoning_effort=reasoning_effort,
            token_marker=token,
            passed=False,
            verification_reason=f"timed out after {task.timeout_s}s",
            wall_time_s=float(task.timeout_s),
            exit_code=-1,
            turns=0,
            tool_calls_total=None,
            timed_out=True,
            error="timeout",
        )
    finally:
        subprocess.run(
            [str(AGY_BIN), "mcp", "remove", server_name],
            capture_output=True,
            text=True,
            check=False,
        )

    payload = _extract_json_block(proc.stdout) or {}
    final_msg = str(payload.get("response", ""))
    turns = int(payload.get("num_turns", 0))
    usage = payload.get("usage") or {}
    uncached_in = int(usage.get("input_tokens", 0))
    cached_tok = int(usage.get("cache_read_tokens", 0))
    out_tok = int(usage.get("output_tokens", 0))
    think_tok = int(usage.get("thinking_tokens", 0))
    # Normalize to gross tokens (uncached + cached input + output) to match Codex & Claude.
    gross_in = uncached_in + cached_tok
    gross_total = gross_in + out_tok
    err = ""
    if payload.get("status") != "SUCCESS" or proc.returncode != 0:
        err = (str(payload.get("error") or "") + " " + proc.stderr).strip()[:500]

    passed, reason = _verify_trial(
        task,
        token,
        final_msg,
        proc.returncode,
        expected_device=expected_device,
        expected_bios_tokens=expected_bios_tokens,
    )
    return TrialResult(
        runner="agy",
        arm=arm,
        task_id=task.task_id,
        model=model,
        reasoning_effort=reasoning_effort,
        token_marker=token,
        passed=passed,
        verification_reason=reason,
        wall_time_s=wall_s,
        exit_code=proc.returncode,
        turns=turns,
        # agy summary JSON does not report exact per-turn tool call counts.
        tool_calls_total=None,
        input_tokens=gross_in,
        cached_input_tokens=cached_tok,
        output_tokens=out_tok,
        reasoning_output_tokens=think_tok,
        total_tokens=gross_total,
        final_message=final_msg[:2000],
        error=err,
    )


def run_trial(
    *,
    runner: str,
    arm: str,
    task: BenchmarkTask,
    model: str,
    reasoning_effort: str,
    host: str,
    user: str,
    keychain_service: str,
    ca_file: str,
    allow_insecure_external_tls: bool,
    expected_device: str,
    expected_bios_tokens: tuple[str, ...],
) -> TrialResult:
    token = f"COLLIDER-{secrets.token_hex(3).upper()}"
    server_name = f"collider-bench-{secrets.token_hex(3)}" if runner == "agy" else "kvm"
    prompt = task.prompt_template.replace("{token}", token).replace(
        "{server_name}", server_name
    )
    l_args = _launcher_args(
        arm=arm,
        task=task,
        host=host,
        user=user,
        keychain_service=keychain_service,
        ca_file=ca_file,
        allow_insecure_external_tls=allow_insecure_external_tls,
    )
    if runner == "codex":
        return _run_codex(
            arm=arm,
            task=task,
            token=token,
            prompt=prompt,
            model=model,
            reasoning_effort=reasoning_effort,
            launcher_args=l_args,
            expected_device=expected_device,
            expected_bios_tokens=expected_bios_tokens,
        )
    if runner == "claude":
        return _run_claude(
            arm=arm,
            task=task,
            token=token,
            prompt=prompt,
            model=model,
            reasoning_effort=reasoning_effort,
            launcher_args=l_args,
            expected_device=expected_device,
            expected_bios_tokens=expected_bios_tokens,
        )
    if runner == "agy":
        return _run_agy(
            arm=arm,
            task=task,
            token=token,
            prompt=prompt,
            server_name=server_name,
            model=model,
            reasoning_effort=reasoning_effort,
            launcher_args=l_args,
            expected_device=expected_device,
            expected_bios_tokens=expected_bios_tokens,
        )
    raise ValueError(f"Unsupported runner: {runner}")


def format_markdown_report(
    results: list[TrialResult],
    runner: str,
    model: str,
    effort: str,
    host: str,
    target_label: str,
) -> str:
    lines = [
        "# GL-RM10 Multi-Provider MCP Benchmark Report",
        "",
        f"- **Timestamp (UTC):** {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Target:** `{host}` ({target_label})",
        f"- **Runner / Model:** `{runner}` / `{model}` (effort: `{effort}`)",
        "",
        "| Arm | Task | Passed | Wall (s) | Turns | Tool Calls | Input Tok | Cached Tok | Output Tok | Gross Total Tok | Tools Used | Notes |",
        "| :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
    ]
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        note = (
            r.verification_reason
            if r.passed
            else f"{r.verification_reason} ({r.error[:80]})"
        )
        tools_str = (
            ", ".join(f"{k}×{v}" for k, v in sorted(r.tool_calls_by_name.items()))
            or "-"
        )
        calls_str = str(r.tool_calls_total) if r.tool_calls_total is not None else "—"
        lines.append(
            f"| `{r.arm}` | `{r.task_id}` | **{status}** | {r.wall_time_s:.1f} | {r.turns} | "
            f"{calls_str} | {r.input_tokens:,} | {r.cached_input_tokens:,} | "
            f"{r.output_tokens:,} | {r.total_tokens:,} | `{tools_str}` | {note} |"
        )
    return "\n".join(lines) + "\n"


def format_repeatability_summary(results: list[TrialResult]) -> str:
    grouped: dict[tuple[str, str, str, str, str], list[TrialResult]] = defaultdict(list)
    for r in results:
        grouped[(r.runner, r.model, r.reasoning_effort, r.arm, r.task_id)].append(r)

    lines = ["\n### Repeatability Summary (Grouped by Runner / Model / Arm / Task)\n"]
    for (runner, model, effort, arm, task_id), group in sorted(grouped.items()):
        passed_runs = [r for r in group if r.passed]
        completed_runs = [r for r in group if not r.timed_out]
        wall_times = sorted(r.wall_time_s for r in group)
        p95_idx = min(len(wall_times) - 1, max(0, int(0.95 * len(wall_times))))
        lines.append(
            f"#### `{arm}` / `{task_id}` (`{runner}`, `{model}`, effort=`{effort}`, N={len(group)})"
        )
        lines.append(
            f"- **Pass Rate:** {len(passed_runs)}/{len(group)} "
            f"({100.0 * len(passed_runs) / len(group):.1f}%)"
        )
        lines.append(
            f"- **Wall Time (s):** median `{statistics.median(wall_times):.1f}s`, "
            f"min `{wall_times[0]:.1f}s`, p95/max `{wall_times[p95_idx]:.1f}s`"
        )
        if completed_runs:
            toks = sorted(r.total_tokens for r in completed_runs)
            tok_p95 = min(len(toks) - 1, max(0, int(0.95 * len(toks))))
            lines.append(
                f"- **Gross Total Tokens (non-timeout N={len(completed_runs)}):** "
                f"median `{int(statistics.median(toks)):,}`, min `{toks[0]:,}`, "
                f"p95/max `{toks[tok_p95]:,}`"
            )
        else:
            lines.append("- **Gross Total Tokens:** unavailable (all runs timed out)")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run GL-RM10 MCP benchmark across Codex, Claude, or agy CLIs."
    )
    parser.add_argument("--runner", default="codex", choices=RUNNERS)
    parser.add_argument("--arms", nargs="+", default=list(ARMS), choices=ARMS)
    parser.add_argument(
        "--tasks", nargs="+", default=["observe"], choices=list(TASKS.keys())
    )
    parser.add_argument("--model", default="gpt-6.1-terra")
    parser.add_argument("--effort", default="low")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--host", default=os.environ.get("COLLIDER_RM10_HOST", ""))
    parser.add_argument("--user", default="admin")
    parser.add_argument("--keychain-service", default="collider-kvm-rm10")
    parser.add_argument(
        "--ca-file", default=os.environ.get("COLLIDER_RM10_CA_FILE", "")
    )
    parser.add_argument(
        "--target-label",
        default="GL-RM10 hardware target",
        help="Human-readable label for the benchmark report header.",
    )
    parser.add_argument(
        "--expected-device",
        default="",
        help="Optional expected substring for settings_about device_name verification.",
    )
    parser.add_argument(
        "--expected-bios-tokens",
        nargs="*",
        default=[],
        help="Optional expected substrings for bios_audit verification (e.g. B360-I 3202 8400).",
    )
    parser.add_argument(
        "--allow-insecure-external-tls",
        action="store_true",
        help="Allow launching external arms that do not support custom CA verification (e.g. glassontin).",
    )
    parser.add_argument(
        "--allow-unsandboxed-agent",
        action="store_true",
        help=(
            "Explicitly opt in to running `codex` or `agy` with host-level permissions "
            "bypassed (required because those CLIs do not restrict to KVM MCP tools only; "
            "`claude` restricts via --allowedTools mcp__kvm__*)."
        ),
    )
    args = parser.parse_args()

    if not args.host.strip():
        raise SystemExit("ERROR: --host or COLLIDER_RM10_HOST is required.")
    if args.runner in ("codex", "agy") and not args.allow_unsandboxed_agent:
        raise SystemExit(
            f"ERROR: Runner `{args.runner}` invokes the agent CLI without host sandboxing, "
            "so untrusted target-screen text could influence local tool calls. "
            "Use `--runner claude` (restricted to mcp__kvm__*) or pass `--allow-unsandboxed-agent` "
            "on an isolated benchmark host to opt in explicitly."
        )

    out_existed = OUT_DIR.exists()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if not out_existed:
        os.chmod(OUT_DIR, 0o700)
    results: list[TrialResult] = []

    for rep in range(1, max(1, args.repeats) + 1):
        for task_id in args.tasks:
            task = TASKS[task_id]
            for arm in args.arms:
                rep_label = f" [{rep}/{args.repeats}]" if args.repeats > 1 else ""
                print(
                    f"==> Running runner={args.runner} arm={arm} task={task_id}{rep_label} "
                    f"model={args.model} ({args.effort})...",
                    flush=True,
                )
                res = run_trial(
                    runner=args.runner,
                    arm=arm,
                    task=task,
                    model=args.model,
                    reasoning_effort=args.effort,
                    host=args.host,
                    user=args.user,
                    keychain_service=args.keychain_service,
                    ca_file=args.ca_file,
                    allow_insecure_external_tls=args.allow_insecure_external_tls,
                    expected_device=args.expected_device,
                    expected_bios_tokens=tuple(args.expected_bios_tokens),
                )
                results.append(res)
                print(
                    f"    {'PASS' if res.passed else 'FAIL'} | {res.wall_time_s:.1f}s | "
                    f"turns={res.turns} | total_tok={res.total_tokens:,} | {res.verification_reason}",
                    flush=True,
                )

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    json_path = OUT_DIR / f"rm10-mcp-benchmark-{args.runner}-{stamp}.json"
    md_path = OUT_DIR / f"rm10-mcp-benchmark-{args.runner}-{stamp}.md"
    json_path.write_text(json.dumps([asdict(r) for r in results], indent=2) + "\n")
    md_report = format_markdown_report(
        results, args.runner, args.model, args.effort, args.host, args.target_label
    )
    if args.repeats > 1:
        md_report += format_repeatability_summary(results)
    md_path.write_text(md_report)
    print("\n" + md_report)
    print(f"Saved JSON: {json_path}")
    print(f"Saved Markdown: {md_path}")


if __name__ == "__main__":
    main()
