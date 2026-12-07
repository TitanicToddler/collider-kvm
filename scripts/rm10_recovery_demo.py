#!/usr/bin/env python3
"""Demonstrate durable SQLite write-ahead journaling & crash reconciliation on RM10.

Simulates a controller process crash mid-HID dispatch, reopens the SQLite journal
in a fresh controller instance, proves the reconciliation gate blocks blind replay
until explicit reconciliation, and resolves the orphaned action cleanly.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import httpx

from collider_kvm.backends.rm10 import RM10Backend, RM10Config
from collider_kvm.interfaces.rm10_mcp import RM10ActionJournal, RM10Controller


async def run_demo() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="collider-recovery-") as tmp:
        db_path = Path(tmp) / "rm10-journal.sqlite"
        target_id = "rm10-192.0.2.10"

        # 1. Process A records intent BEFORE HID I/O, then crashes before recording outcome.
        proc_a = RM10ActionJournal(db_path)
        action_id = proc_a.record_intent(
            target_id=target_id,
            tool="click_text",
            params={
                "query": "Format Disk",
                "x": 1280,
                "y": 820,
                "risk": "consequential",
            },
            before_frame_sha="a1b2c3d4e5f60000",
        )
        proc_a.close()  # Simulated abrupt process death while status == 'in_flight'

        # 2. Process B restarts and attempts a replay through RM10Controller.
        hid_calls: list[str] = []

        def mock_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/api/hid/"):
                hid_calls.append(request.url.path)
            return httpx.Response(200, json={"ok": True})

        proc_b = RM10ActionJournal(db_path)
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="demo", target_id=target_id),
            transport=httpx.MockTransport(mock_handler),
        )
        controller = RM10Controller(backend=backend, journal=proc_b)
        try:
            pending = proc_b.uncertain_or_inflight(target_id=target_id)
            assert len(pending) == 1 and pending[0]["action_id"] == action_id
            assert pending[0]["status"] == "in_flight"

            # Reconciliation gate MUST block blind replay before touching the wire.
            blocked, _ = await controller.run_journaled_action(
                tool="click_text",
                params={"query": "Format Disk"},
                action_coro=backend.send_keys_direct(["Enter"]),
                verify="none",
                wait_ms=0,
            )
            gate_blocked = bool(
                blocked.get("ok") is False
                and blocked.get("blocked_by_unresolved_journal") is True
                and not hid_calls
            )
            assert gate_blocked

            # 3. Process B explicitly reconciles the orphaned action via reconcile_action().
            rec = await controller.reconcile_action(
                action_id,
                disposition="abandoned",
                note="reconciled_after_process_restart: frame changed; do not replay",
            )
            assert rec["ok"] is True and rec["remaining_unresolved"] == 0
            recent = proc_b.recent(limit=5, target_id=target_id)
            return {
                "recovered_action_id": action_id,
                "detected_inflight_on_restart": True,
                "blind_replay_prevented": gate_blocked,
                "final_journal_record": recent[0],
            }
        finally:
            await backend.aclose()
            proc_b.close()


def main() -> None:
    report = asyncio.run(run_demo())
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
