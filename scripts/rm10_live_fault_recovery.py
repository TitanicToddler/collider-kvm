#!/usr/bin/env python3
"""Live bare-metal SIGKILL crash-recovery trial on GL-RM10 + ASUS ROG UEFI BIOS.

Proves on real physical hardware that Collider KVM's write-ahead SQLite WAL
journal and controller reconciliation gate prevent blind replay of a toggle key
(F7: EZ Mode <-> Advanced Mode) when the controller process is abruptly killed
mid-action with SIGKILL:

  1. Preflight verifies the physical target starts in UEFI EZ Mode.
  2. Worker process records `in_flight` intent for F7 in SQLite WAL, sends F7
     to the physical ASUS ROG BIOS, then immediately dies via SIGKILL BEFORE
     recording acknowledgement.
  3. Recovery process reopens the same SQLite WAL journal through RM10Controller,
     confirms the orphaned `in_flight` F7 intent blocks any new HID mutation
     (`blocked_by_unresolved_journal=True`), verifies via local OCR that
     Advanced Mode is ALREADY active, and resolves the action via
     `reconcile_action()` WITHOUT blindly replaying F7.
  4. Recovery process then cleanly sends F7 once to restore EZ Mode and verifies
     EZ Mode is active again (100% non-destructive).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from collider_kvm.backends.rm10 import RM10Backend, RM10Config
from collider_kvm.interfaces.rm10_mcp import RM10ActionJournal, RM10Controller
from collider_kvm.vision.ocr import LocalOCREngine


def _get_password(service: str, user: str) -> str:
    return subprocess.check_output(
        ["security", "find-generic-password", "-s", service, "-a", user, "-w"],
        text=True,
    ).strip()


def _detect_bios_mode(texts: list[str]) -> str:
    joined = " ".join(texts).lower()
    compact = joined.replace(" ", "")
    if "utility-advancedmode" in compact or "myfavorites" in compact:
        return "advanced_mode"
    if "utility-ezmode" in compact or "ezsystemtuning" in compact:
        return "ez_mode"
    return "unknown"


async def _worker_crash_mid_toggle(
    *, host: str, user: str, password: str, ca_file: Path | None, db_path: Path
) -> None:
    backend = RM10Backend(
        RM10Config(
            host=host,
            username=user,
            password=password,
            ca_file=ca_file if (ca_file is not None and ca_file.is_file()) else None,
            target_id=f"rm10-{host}",
        )
    )
    journal = RM10ActionJournal(db_path)
    try:
        before = await backend.capture_frame()
        journal.record_intent(
            target_id=f"rm10-{host}",
            tool="press_keys",
            params={"keys": ["F7"], "purpose": "toggle_ez_to_advanced"},
            before_frame_sha=before.sha256,
        )
        # Dispatch real physical F7 to ASUS ROG UEFI BIOS...
        await backend.send_keys_direct(["F7"], hold_ms=60)
        # ...then simulate abrupt process death BEFORE recording acknowledgement!
        os.kill(os.getpid(), signal.SIGKILL)
    finally:
        await backend.aclose()
        journal.close()


async def _run_recovery_trial(
    *, host: str, user: str, service: str, ca_file: Path | None
) -> dict[str, object]:
    password = _get_password(service, user)
    ocr = LocalOCREngine()
    valid_ca = ca_file if (ca_file is not None and ca_file.is_file()) else None

    with tempfile.TemporaryDirectory(prefix="collider-live-crash-") as tmp:
        db_path = Path(tmp) / "live-rm10-journal.sqlite"

        # 1. Verify starting state is strictly EZ Mode before touching HID.
        backend = RM10Backend(
            RM10Config(
                host=host,
                username=user,
                password=password,
                ca_file=valid_ca,
                target_id=f"rm10-{host}",
            )
        )
        try:
            start_frame = await backend.capture_frame()
            start_lines = [e.text for e in ocr.extract(start_frame.jpeg_bytes)]
            start_mode = _detect_bios_mode(start_lines)
        finally:
            await backend.aclose()

        if start_mode != "ez_mode":
            return {
                "target": host,
                "start_mode": start_mode,
                "error": f"Precondition failed: expected start_mode='ez_mode', got {start_mode!r}",
                "passed": False,
            }

        # 2. Spawn real child process that dispatches F7 and dies via SIGKILL.
        t0 = time.monotonic()
        env = os.environ.copy()
        env["COLLIDER_LIVE_CRASH_PW"] = password
        child_cmd = [
            sys.executable,
            __file__,
            "--worker",
            "--host",
            host,
            "--user",
            user,
            "--db",
            str(db_path),
        ]
        if valid_ca is not None:
            child_cmd.extend(["--ca-file", str(valid_ca)])
        child = subprocess.run(
            child_cmd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        worker_killed_by_sigkill = child.returncode == -signal.SIGKILL

        # Give ASUS ROG UEFI a brief moment to finish rendering Advanced Mode.
        await asyncio.sleep(1.0)

        # 3. Fresh recovery controller reopens SQLite WAL journal and verifies gate.
        journal = RM10ActionJournal(db_path)
        backend2 = RM10Backend(
            RM10Config(
                host=host,
                username=user,
                password=password,
                ca_file=valid_ca,
                target_id=f"rm10-{host}",
            )
        )
        controller = RM10Controller(backend=backend2, ocr=ocr, journal=journal)
        try:
            pending = journal.uncertain_or_inflight(target_id=f"rm10-{host}")
            if len(pending) != 1 or pending[0]["status"] != "in_flight":
                return {
                    "target": host,
                    "start_mode": start_mode,
                    "worker_killed_by_sigkill": worker_killed_by_sigkill,
                    "orphaned_inflight_detected": False,
                    "error": f"Expected 1 in_flight row, found {pending!r}",
                    "passed": False,
                }
            orphaned_id = str(pending[0]["action_id"])

            # Prove the reconciliation gate refuses blind replay before reconciliation.
            blocked_attempt, _ = await controller.run_journaled_action(
                tool="press_keys",
                params={"keys": ["F7"]},
                action_coro=backend2.send_keys_direct(["F7"], hold_ms=60),
                verify="none",
                wait_ms=0,
            )
            gate_blocked_replay = bool(
                blocked_attempt.get("ok") is False
                and blocked_attempt.get("blocked_by_unresolved_journal") is True
            )

            after_crash_frame = await backend2.capture_frame()
            after_lines = [e.text for e in ocr.extract(after_crash_frame.jpeg_bytes)]
            after_mode = _detect_bios_mode(after_lines)
            frame_changed = after_crash_frame.sha256 != start_frame.sha256
            reconciled_applied = after_mode == "advanced_mode" and frame_changed

            await controller.reconcile_action(
                orphaned_id,
                disposition="confirmed_applied" if reconciled_applied else "abandoned",
                note=(
                    f"post_crash_mode={after_mode} elapsed_ms={round((time.monotonic() - t0) * 1000)}"
                ),
            )

            # 4. Cleanly restore EZ Mode through the controller now that the gate is clear.
            restored_mode = after_mode
            if after_mode == "advanced_mode":
                restore_res, _ = await controller.run_journaled_action(
                    tool="press_keys",
                    params={"keys": ["F7"], "purpose": "restore_ez_mode"},
                    action_coro=backend2.send_keys_direct(["F7"], hold_ms=60),
                    verify="none",
                    wait_ms=0,
                )
                if restore_res.get("ok"):
                    await asyncio.sleep(1.0)
                    restored_frame = await backend2.capture_frame()
                    restored_lines = [
                        e.text for e in ocr.extract(restored_frame.jpeg_bytes)
                    ]
                    restored_mode = _detect_bios_mode(restored_lines)

            return {
                "target": host,
                "start_mode": start_mode,
                "worker_exit_code": child.returncode,
                "worker_killed_by_sigkill": worker_killed_by_sigkill,
                "orphaned_inflight_detected": True,
                "orphaned_action_id": orphaned_id,
                "gate_blocked_replay": gate_blocked_replay,
                "post_crash_observed_mode": after_mode,
                "frame_changed": frame_changed,
                "blind_replay_prevented": gate_blocked_replay and reconciled_applied,
                "restored_mode": restored_mode,
                "passed": (
                    worker_killed_by_sigkill
                    and gate_blocked_replay
                    and frame_changed
                    and reconciled_applied
                    and restored_mode == "ez_mode"
                ),
            }
        finally:
            await backend2.aclose()
            journal.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Live SIGKILL crash-recovery trial on GL-RM10 + ASUS ROG BIOS."
    )
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--host", default=os.environ.get("COLLIDER_RM10_HOST", ""))
    parser.add_argument("--user", default="admin")
    parser.add_argument("--keychain-service", default="collider-kvm-rm10")
    parser.add_argument(
        "--ca-file", default=os.environ.get("COLLIDER_RM10_CA_FILE", "")
    )
    parser.add_argument("--db", default="")
    args = parser.parse_args()

    if not args.host.strip():
        raise SystemExit("ERROR: --host or COLLIDER_RM10_HOST is required.")
    ca_path = Path(args.ca_file).expanduser() if args.ca_file.strip() else None
    if ca_path is not None and not ca_path.is_file():
        raise SystemExit(f"ERROR: --ca-file does not exist: {ca_path}")

    if args.worker:
        asyncio.run(
            _worker_crash_mid_toggle(
                host=args.host,
                user=args.user,
                password=os.environ.get("COLLIDER_LIVE_CRASH_PW", ""),
                ca_file=ca_path,
                db_path=Path(args.db),
            )
        )
        return

    report = asyncio.run(
        _run_recovery_trial(
            host=args.host,
            user=args.user,
            service=args.keychain_service,
            ca_file=ca_path,
        )
    )
    print(json.dumps(report, indent=2))
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
