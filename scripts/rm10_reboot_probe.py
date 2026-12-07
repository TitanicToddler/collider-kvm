#!/usr/bin/env python3
"""Live bare-metal OS-initiated reboot & resolution-transition probe over GL-RM10.

Opens a terminal on a logged-in Ubuntu target, verifies a terminal opened before
typing `systemctl reboot`, then polls RM10Backend.capture_frame() continuously
for up to `--duration` seconds, recording:
  - Every resolution change (e.g. 1920x1080 -> 2560x1440 -> 1920x1080)
  - Any HTTP errors / no-signal drops / identical-frame durations
  - Active-rect (pillarbox) changes
  - OCR milestones (BIOS splash, GRUB, Ubuntu login screen)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from collider_kvm.backends.rm10 import RM10Backend, RM10Config
from collider_kvm.vision.ocr import LocalOCREngine


def _get_password(service: str, user: str) -> str:
    return subprocess.check_output(
        ["security", "find-generic-password", "-s", service, "-a", user, "-w"],
        text=True,
    ).strip()


def _looks_like_terminal(texts: list[str]) -> bool:
    joined = " ".join(texts).lower()
    markers = ("@:", "$", "terminal", "bash", "zsh", "~")
    return any(m in joined for m in markers)


async def run_probe(
    *,
    host: str,
    user: str,
    service: str,
    ca_file: Path | None,
    duration_s: int,
    login_marker: str = "",
) -> dict[str, Any]:
    password = _get_password(service, user)
    ocr = LocalOCREngine()
    valid_ca = ca_file if (ca_file is not None and ca_file.is_file()) else None
    backend = RM10Backend(
        RM10Config(
            host=host,
            username=user,
            password=password,
            ca_file=valid_ca,
            request_timeout_seconds=8.0,
            target_id=f"rm10-{host}",
        )
    )
    events: list[dict[str, Any]] = []
    resolutions_seen: list[str] = []
    errors_seen: list[dict[str, Any]] = []

    try:
        # 1. Capture pre-reboot baseline frame.
        f0 = await backend.capture_frame()
        last_res = f"{f0.width}x{f0.height}"
        resolutions_seen.append(last_res)
        last_sha = f0.sha256
        events.append(
            {"t": 0.0, "event": "baseline", "res": last_res, "sha": last_sha[:10]}
        )

        # 2. Open Ubuntu terminal and verify focus before typing `systemctl reboot`.
        await backend.send_keys_direct(["ControlLeft", "AltLeft", "KeyT"], hold_ms=60)
        await asyncio.sleep(1.5)
        f_term = await backend.capture_frame()
        term_texts = [
            e.text for e in await asyncio.to_thread(ocr.extract, f_term.jpeg_bytes)
        ]
        if f_term.sha256 == f0.sha256 or not _looks_like_terminal(term_texts):
            return {
                "target": host,
                "reached_ubuntu_login": False,
                "error": (
                    "Aborted before typing `systemctl reboot`: terminal window did not "
                    "visibly open after Ctrl+Alt+T."
                ),
                "events": events,
            }

        await backend.type_text_direct("systemctl reboot", press_enter=True)

        t0 = time.monotonic()
        events.append({"t": 0.0, "event": "reboot_dispatched"})

        reached_login = False
        identical_frame_streak = 0
        max_identical_frame_streak = 0
        polls = 0
        extra_marker = login_marker.strip().lower()

        while time.monotonic() - t0 < duration_s:
            elapsed = round(time.monotonic() - t0, 2)
            polls += 1
            try:
                frame = await backend.capture_frame()
                res_str = f"{frame.width}x{frame.height}"
                if res_str != last_res:
                    resolutions_seen.append(res_str)
                    events.append(
                        {
                            "t": elapsed,
                            "event": "resolution_change",
                            "from": last_res,
                            "to": res_str,
                            "active_rect": list(backend.active_rect),
                        }
                    )
                    last_res = res_str

                if frame.sha256 == last_sha:
                    identical_frame_streak += 1
                    max_identical_frame_streak = max(
                        max_identical_frame_streak, identical_frame_streak
                    )
                else:
                    if identical_frame_streak >= 4:
                        events.append(
                            {
                                "t": elapsed,
                                "event": "frame_changed_after_static_streak",
                                "identical_frame_polls": identical_frame_streak,
                            }
                        )
                    identical_frame_streak = 0
                    last_sha = frame.sha256

                    els = await asyncio.to_thread(ocr.extract, frame.jpeg_bytes)
                    sample = " | ".join(e.text for e in els[:6])
                    lower = sample.lower()
                    tag = ""
                    if (
                        "rog" in lower
                        or "american megatrends" in lower
                        or "press del" in lower
                    ):
                        tag = "bios_post"
                    elif "grub" in lower or "gnu" in lower:
                        tag = "grub"
                    elif (
                        "not listed" in lower
                        or "sign in" in lower
                        or (extra_marker and extra_marker in lower)
                    ):
                        tag = "ubuntu_login"
                        reached_login = True
                    if tag or (els and elapsed > 5.0 and len(events) < 25):
                        events.append(
                            {
                                "t": elapsed,
                                "event": tag or "frame_text",
                                "res": res_str,
                                "sample": sample[:120],
                            }
                        )
                    if reached_login:
                        break
            except Exception as exc:
                err_str = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                errors_seen.append({"t": elapsed, "error": err_str[:160]})
                events.append(
                    {"t": elapsed, "event": "capture_error", "error": err_str[:120]}
                )

            await asyncio.sleep(0.5)

        return {
            "target": host,
            "total_polls": polls,
            "resolutions_seen": resolutions_seen,
            "capture_errors_count": len(errors_seen),
            "max_identical_frame_polls": max_identical_frame_streak,
            "reached_ubuntu_login": reached_login,
            "total_boot_time_s": round(time.monotonic() - t0, 2),
            "events": events,
        }
    finally:
        await backend.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Live GL-RM10 OS-initiated reboot & resolution probe."
    )
    parser.add_argument("--host", default=os.environ.get("COLLIDER_RM10_HOST", ""))
    parser.add_argument("--user", default="admin")
    parser.add_argument("--keychain-service", default="collider-kvm-rm10")
    parser.add_argument(
        "--ca-file", default=os.environ.get("COLLIDER_RM10_CA_FILE", "")
    )
    parser.add_argument("--duration", type=int, default=90)
    parser.add_argument(
        "--login-marker",
        default="",
        help="Optional case-insensitive OCR substring that confirms the OS login screen.",
    )
    args = parser.parse_args()

    if not args.host.strip():
        raise SystemExit("ERROR: --host or COLLIDER_RM10_HOST is required.")
    ca_path = Path(args.ca_file).expanduser() if args.ca_file.strip() else None
    if ca_path is not None and not ca_path.is_file():
        raise SystemExit(f"ERROR: --ca-file does not exist: {ca_path}")

    report = asyncio.run(
        run_probe(
            host=args.host,
            user=args.user,
            service=args.keychain_service,
            ca_file=ca_path,
            duration_s=args.duration,
            login_marker=args.login_marker,
        )
    )
    print(json.dumps(report, indent=2))
    if not report.get("reached_ubuntu_login"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
