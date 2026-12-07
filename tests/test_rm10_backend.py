"""Offline unit & regression tests for RM10Backend, LocalOCR, and RM10 MCP server."""

from __future__ import annotations

import asyncio
import io
import os
import stat
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from collider_kvm.backends.rm10 import (
    PolicyError,
    RM10Backend,
    RM10Config,
    detect_active_rect,
    normalize_key_code,
    pixel_to_hid_abs,
    sanitize_error,
)
from collider_kvm.contracts.actions import Action, KeyPress, PointerClick, Scroll
from collider_kvm.contracts.observations import Point
from collider_kvm.interfaces.rm10_mcp import (
    RM10ActionJournal,
    RM10Controller,
    build_mcp_server,
    parse_blocked_keys_from_env,
)
from collider_kvm.vision.ocr import (
    TextElement,
    compute_dirty_bbox,
    diff_elements,
    encode_jpeg,
    encode_roi_crop,
    find_matching_elements,
)


def _sample_jpeg(
    width: int = 320, height: int = 180, color: tuple[int, int, int] = (20, 40, 80)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_normalize_key_code_and_hid_mapping() -> None:
    assert normalize_key_code("Win") == "MetaLeft"
    assert normalize_key_code("r") == "KeyR"
    assert normalize_key_code("f4") == "F4"
    assert normalize_key_code("AltLeft") == "AltLeft"

    hx, hy = pixel_to_hid_abs(0, 0, 2560, 1440)
    assert hx < -32700 and hy < -32700
    cx, cy = pixel_to_hid_abs(1280, 720, 2560, 1440)
    assert abs(cx) <= 20 and abs(cy) <= 30
    with pytest.raises(ValueError):
        pixel_to_hid_abs(2560, 0, 2560, 1440)


def test_ocr_matching_strict_vs_fuzzy_diff_and_crop() -> None:
    before = [
        TextElement("System", 0.99, 10, 10, 60, 20, 40, 20),
        TextElement("Display", 0.95, 10, 40, 60, 20, 40, 50),
    ]
    after = [
        TextElement("System", 0.99, 10, 10, 60, 20, 40, 20),
        TextElement("About", 0.98, 10, 80, 50, 20, 35, 90),
    ]
    assert find_matching_elements(after, "about")[0].text == "About"
    diff = diff_elements(before, after)
    assert [e["text"] for e in diff["added"]] == ["About"]
    assert [e["text"] for e in diff["removed"]] == ["Display"]

    # Strict default rejects negated labels and substring collisions.
    tricky = [
        TextElement("Do not save", 0.99, 10, 10, 100, 20, 60, 20),
        TextElement("Bookmarks", 0.99, 10, 40, 100, 20, 60, 50),
        TextElement("Save", 0.99, 120, 10, 50, 20, 145, 20),
    ]
    save_matches = find_matching_elements(tricky, "Save")
    assert [m.text for m in save_matches] == ["Save"]
    assert find_matching_elements(tricky, "OK") == []

    # Compact spaceless BIOS labels match strictly; OCR lookalikes require fuzzy=True.
    bios_els = [
        TextElement("EzMode(F7)", 0.94, 10, 10, 90, 20, 55, 20),
        TextElement("Mem0ry:16384MB", 0.92, 10, 40, 120, 20, 70, 50),
        TextElement("UEFIBlOSUtility", 0.95, 10, 70, 130, 20, 75, 80),
    ]
    assert find_matching_elements(bios_els, "EZ Mode")[0].text == "EzMode(F7)"
    assert find_matching_elements(bios_els, "Memory") == []
    assert (
        find_matching_elements(bios_els, "Memory", fuzzy=True)[0].text
        == "Mem0ry:16384MB"
    )
    assert (
        find_matching_elements(bios_els, "UEFI BIOS", fuzzy=True)[0].text
        == "UEFIBlOSUtility"
    )

    jpeg_out, w, h = encode_jpeg(
        _sample_jpeg(400, 200), max_width=200, region=(50, 50, 100, 80)
    )
    assert w == 100 and h == 80 and len(jpeg_out) > 100


def test_rm10_backend_contract_observe_send_and_relogin() -> None:
    calls: list[tuple[str, str, dict[str, str]]] = []
    frame_a = _sample_jpeg(320, 180, (10, 20, 30))
    auth_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        # Default auth is header-only: token must never appear in query string.
        assert "auth_token" not in params
        calls.append((request.method, path, params))
        if path == "/api/auth/login":
            auth_calls["count"] += 1
            return httpx.Response(
                200,
                json={"ok": True, "result": {"token": f"tok-{auth_calls['count']}"}},
            )
        if path == "/streamer/snapshot":
            if (
                auth_calls["count"] == 1
                and request.headers.get("token") == "tok-1"
                and len(calls) > 4
            ):
                return httpx.Response(403, json={"ok": False})
            return httpx.Response(
                200, content=frame_a, headers={"content-type": "image/jpeg"}
            )
        if path.startswith("/api/hid/"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    async def scenario() -> None:
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret", target_id="rm10-test"),
            transport=httpx.MockTransport(handler),
        )
        try:
            obs = await backend.observe()
            assert obs.geometry.native.width == 320
            assert obs.connection_generation == 1

            ack = await backend.send(
                Action(
                    run_id="r1",
                    action_id="a1",
                    target_id="rm10-test",
                    observation_id=obs.observation_id,
                    connection_generation=1,
                    operation=PointerClick(point=Point(space="native", x=160, y=90)),
                    risk="low",
                )
            )
            assert ack.status == "accepted"
            assert ack.application == "unknown"

            # Reusing the same observation_id must be rejected pre-I/O.
            ack2 = await backend.send(
                Action(
                    run_id="r1",
                    action_id="a2",
                    target_id="rm10-test",
                    observation_id=obs.observation_id,
                    connection_generation=1,
                    operation=KeyPress(key="Enter"),
                    risk="low",
                )
            )
            assert ack2.status == "rejected"
            assert ack2.application == "not_applied"
            assert ack2.error is not None and ack2.error.code == "stale_observation"

            # Next observe triggers 403 -> automatic relogin -> generation increments to 2.
            obs2 = await backend.observe()
            assert obs2.connection_generation == 2

            # Scroll inverts delta_y for GLKVM convention.
            ack3 = await backend.send(
                Action(
                    run_id="r1",
                    action_id="a3",
                    target_id="rm10-test",
                    observation_id=obs2.observation_id,
                    connection_generation=2,
                    operation=Scroll(delta_y=5),
                    risk="low",
                )
            )
            assert ack3.status == "accepted"
            wheel_calls = [
                p for _, path, p in calls if path == "/api/hid/events/send_mouse_wheel"
            ]
            assert sum(int(p["delta_y"]) for p in wheel_calls) == -5
            assert len(wheel_calls) == 2
        finally:
            await backend.aclose()

    asyncio.run(scenario())


def test_rm10_action_journal_permissions_and_uncertainty(tmp_path: Path) -> None:
    journal_dir = tmp_path / "secure_journal"
    db = journal_dir / "journal.sqlite"
    journal = RM10ActionJournal(db)
    assert stat.S_IMODE(os.stat(journal_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(db).st_mode) == 0o600

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        raise httpx.ConnectError("simulated network drop mid-HID")

    class StubOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return [TextElement("OK", 0.99, 10, 10, 40, 20, 30, 20)]

    async def scenario() -> None:
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(failing_handler),
        )
        try:
            controller = RM10Controller(backend=backend, journal=journal, ocr=StubOCR())  # type: ignore[arg-type]
            payload, img = await controller.observe(mode="ocr")
            assert img is None
            assert payload["line_count"] == 1

            res, _ = await controller.click_text("OK", verify="diff", wait_ms=0)
            assert res["ok"] is False
            assert res["status"] == "uncertain"
            assert res["requested_target"]["text"] == "OK"
            target_id = (await backend.status()).target_id
            uncertain = journal.uncertain_or_inflight(target_id=target_id)
            assert len(uncertain) == 1
            assert uncertain[0]["tool"] == "click_text"
            assert uncertain[0]["status"] == "uncertain"
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_token_redaction_in_errors_and_journal(tmp_path: Path) -> None:
    secret_tok = "SUPER_SECRET_RM10_TOKEN_999"
    assert secret_tok not in sanitize_error(
        RuntimeError(
            f"Client error '500' for url 'https://192.0.2.10/api/hid/events/send_key?auth_token={secret_tok}&key=Enter'"
        )
    )

    def failing_500_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200, json={"ok": True, "result": {"token": secret_tok}}
            )
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        return httpx.Response(500, text="internal error", request=request)

    class EmptyOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return []

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "redact.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret", token_in_query=True),
            transport=httpx.MockTransport(failing_500_handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=EmptyOCR())  # type: ignore[arg-type]
            res, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["Enter"]},
                action_coro=backend.send_keys_direct(["Enter"]),
                verify="none",
                wait_ms=0,
            )
            assert res["ok"] is False
            assert secret_tok not in str(res)
            target_id = (await backend.status()).target_id
            rows = journal.uncertain_or_inflight(target_id=target_id)
            assert len(rows) == 1
            assert secret_tok not in str(rows[0])
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_reconciliation_gate_blocks_replay_until_reconciled(tmp_path: Path) -> None:
    hid_calls: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        if request.url.path.startswith("/api/hid/"):
            hid_calls.append(request.url.path)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    class EmptyOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return []

    async def scenario() -> None:
        db = tmp_path / "gate.sqlite"
        journal = RM10ActionJournal(db)
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret", target_id="rm10-gate"),
            transport=httpx.MockTransport(ok_handler),
        )
        try:
            # Simulate an orphaned in_flight row left behind by a SIGKILL crash.
            orphan_id = journal.record_intent(
                target_id="rm10-gate",
                tool="press_keys",
                params={"keys": ["F7"]},
                before_frame_sha="deadbeef",
            )
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=EmptyOCR())  # type: ignore[arg-type]

            # New HID mutation must be blocked BEFORE touching the wire.
            blocked, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["F7"]},
                action_coro=backend.send_keys_direct(["F7"]),
                verify="none",
                wait_ms=0,
            )
            assert blocked["ok"] is False
            assert blocked["blocked_by_unresolved_journal"] is True
            assert hid_calls == []

            # release_all must still work during recovery.
            rel, _ = await ctrl.run_journaled_action(
                tool="release_all",
                params={},
                action_coro=backend.release_all_direct(),
                verify="none",
                wait_ms=0,
                allow_when_unresolved=True,
            )
            assert rel["ok"] is True

            # Reconcile the orphaned action, then press_keys succeeds.
            rec = await ctrl.reconcile_action(
                orphan_id, disposition="confirmed_applied", note="verified via OCR"
            )
            assert rec["ok"] is True
            assert rec["remaining_unresolved"] == 0

            resumed, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["F7"]},
                action_coro=backend.send_keys_direct(["F7"]),
                verify="none",
                wait_ms=0,
            )
            assert resumed["ok"] is True
            assert any("/send_key" in p for p in hid_calls)
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_blocked_keys_enforced_across_all_paths(tmp_path: Path) -> None:
    hid_calls: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        if request.url.path.startswith("/api/hid/"):
            hid_calls.append(request.url.path)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    class EmptyOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return []

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "blocked.sqlite")
        backend = RM10Backend(
            RM10Config(
                host="192.0.2.10",
                password="secret",
                blocked_keys=("F10",),
            ),
            transport=httpx.MockTransport(ok_handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=EmptyOCR())  # type: ignore[arg-type]

            r1, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["f10"]},
                action_coro=backend.send_keys_direct(["f10"]),
                verify="none",
                wait_ms=0,
            )
            assert r1["ok"] is False and r1["status"] == "rejected"

            r2, _ = await ctrl.run_steps(
                [{"op": "press_keys", "keys": ["F10"]}], verify="none"
            )
            assert r2["ok"] is False and r2["failed_step"] == 0

            r3 = await ctrl.wait_for_boot_phase(
                "bios", timeout_s=1, poll_ms=100, press_key_while_waiting="F10"
            )
            assert r3["reached"] is False
            assert "blocked" in str(r3.get("error", "")).lower()

            # Zero HID wire calls and zero uncertain/in_flight rows left behind!
            assert hid_calls == []
            target_id = (await backend.status()).target_id
            assert journal.uncertain_or_inflight(target_id=target_id) == []
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_key_release_on_cancellation_and_failed_keyup() -> None:
    events: list[tuple[str, str]] = []
    fail_keyup = {"active": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/api/hid/events/send_key":
            key = request.url.params.get("key", "")
            state = request.url.params.get("state", "")
            events.append((key, state))
            if fail_keyup["active"] and state == "0":
                return httpx.Response(500, text="keyup failed", request=request)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> None:
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(handler),
        )
        try:
            # 1. Cancellation during hold_ms still releases held keys.
            task = asyncio.create_task(
                backend.send_keys_direct(["ControlLeft", "KeyC"], hold_ms=5000)
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ("KeyC", "0") in events
            assert ("ControlLeft", "0") in events
            assert backend.held_keys == ()

            # 2. Failed key-up keeps the key tracked in held_keys and raises.
            events.clear()
            fail_keyup["active"] = True
            with pytest.raises(RuntimeError, match=r"Failed to release key\(s\)"):
                await backend.send_keys_direct(["KeyA"], hold_ms=10)
            assert "KeyA" in backend.held_keys
        finally:
            await backend.aclose()

    asyncio.run(scenario())


def test_run_steps_upfront_validation_rejects_bad_step_before_step_zero(
    tmp_path: Path,
) -> None:
    hid_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        if request.url.path.startswith("/api/hid/"):
            hid_calls.append(request.url.path)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    class EmptyOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return []

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "validate.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=EmptyOCR())  # type: ignore[arg-type]
            # Step 1 has invalid op, so step 0 must NOT execute.
            res1, _ = await ctrl.run_steps(
                [
                    {"op": "press_keys", "keys": ["Enter"]},
                    {"op": "bogus_op"},
                ],
                verify="none",
            )
            assert res1["ok"] is False
            assert hid_calls == []

            # String "false" for strict boolean press_enter must be rejected upfront.
            res2, _ = await ctrl.run_steps(
                [
                    {"op": "press_keys", "keys": ["Enter"]},
                    {"op": "type_text", "text": "hello", "press_enter": "false"},
                ],
                verify="none",
            )
            assert res2["ok"] is False
            assert hid_calls == []
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_hid_401_triggers_relogin_and_out_of_bounds_click_rejected(
    tmp_path: Path,
) -> None:
    auth_calls = {"count": 0}
    hid_attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            auth_calls["count"] += 1
            return httpx.Response(
                200,
                json={"ok": True, "result": {"token": f"tok-{auth_calls['count']}"}},
            )
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg(320, 180))
        if request.url.path.startswith("/api/hid/"):
            hid_attempts["count"] += 1
            if hid_attempts["count"] == 1:
                return httpx.Response(401, json={"ok": False})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    class EmptyOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return []

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "relogin.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=EmptyOCR())  # type: ignore[arg-type]
            # Out-of-bounds click is rejected pre-dispatch and does NOT poison the journal.
            oob, _ = await ctrl.run_journaled_action(
                tool="click_at",
                params={"x": 9999, "y": 9999},
                action_coro=backend.click_direct(9999, 9999),
                verify="none",
                wait_ms=0,
            )
            assert oob["ok"] is False and oob["status"] == "rejected"
            target_id = (await backend.status()).target_id
            assert journal.uncertain_or_inflight(target_id=target_id) == []

            # Valid HID call hits 401 once, relogins, and succeeds.
            ok_res, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["Enter"]},
                action_coro=backend.send_keys_direct(["Enter"]),
                verify="none",
                wait_ms=0,
            )
            assert ok_res["ok"] is True
            assert auth_calls["count"] == 2
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_dirty_bbox_auto_roi_crop_and_run_steps(tmp_path: Path) -> None:
    img_a = Image.new("RGB", (640, 360), (20, 20, 20))
    img_b = img_a.copy()
    for x in range(40, 120):
        for y in range(30, 80):
            img_b.putpixel((x, y), (240, 240, 240))
    buf_a, buf_b = io.BytesIO(), io.BytesIO()
    img_a.save(buf_a, format="JPEG")
    img_b.save(buf_b, format="JPEG")
    dirty = compute_dirty_bbox(buf_a.getvalue(), buf_b.getvalue())
    assert dirty is not None
    dx, dy, dw, dh = dirty
    assert dx <= 40 and dy <= 30 and dw < 300 and dh < 200
    assert compute_dirty_bbox(buf_a.getvalue(), buf_a.getvalue()) is None

    db = tmp_path / "steps.sqlite"
    journal = RM10ActionJournal(db)
    frame_bytes = buf_b.getvalue()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=frame_bytes)
        return httpx.Response(200, json={"ok": True})

    class StubOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return [
                TextElement("RM1o", 0.72, 40, 30, 60, 24, 70, 42),
                TextElement("Untitled - Notepad", 0.98, 100, 10, 180, 24, 190, 22),
            ]

    async def scenario() -> None:
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(ok_handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=StubOCR())  # type: ignore[arg-type]
            found, crop_bytes = await ctrl.find_text("RM1o", crop_if_low_conf=True)
            assert found["found"] is True
            assert crop_bytes is not None and "auto_roi_crop" in found

            roi, rw, rh = encode_roi_crop(
                frame_bytes, TextElement("RM1o", 0.72, 40, 30, 60, 24, 70, 42)
            )
            assert rw > 0 and rh > 0 and len(roi) > 50

            res, _ = await ctrl.run_steps(
                [
                    {"op": "press_keys", "keys": ["Win", "r"]},
                    {"op": "type_text", "text": "notepad", "press_enter": True},
                    {"op": "wait_for_text", "text": "Notepad", "timeout_ms": 500},
                ],
                verify="none",
            )
            assert res["ok"] is True
            assert res["steps_completed"] == 3
            assert len(journal.recent(10)) == 2

            fail_res, _ = await ctrl.run_steps(
                [{"op": "wait_for_text", "text": "NEVER_PRESENT", "timeout_ms": 100}],
                verify="none",
            )
            assert fail_res["ok"] is False
            assert fail_res["failed_step"] == 0
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_rm10_no_signal_snapshot_is_read_only_and_sanitized() -> None:
    mutating_posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(503, content=b"")
        if request.method == "POST":
            mutating_posts.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> None:
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(RuntimeError, match="snapshot unavailable"):
                await backend.capture_frame()
            assert mutating_posts == []
        finally:
            await backend.aclose()

    asyncio.run(scenario())


def test_pillarbox_detection_scroll_until_and_vision_fallback(
    tmp_path: Path,
) -> None:
    # 1. Symmetric pillarbox bars for a 16:10 display (576x360 = 1.60 inside 640x360).
    img = Image.new("RGB", (640, 360), (10, 10, 10))
    for x in range(32, 608):
        for y in range(0, 360):
            img.putpixel((x, y), (180, 180, 180))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    left, top, active_w, active_h = detect_active_rect(buf.getvalue())
    assert abs(left - 32) <= 6 and top == 0 and abs(active_w - 576) <= 12
    hx, _ = pixel_to_hid_abs(
        left, 180, 640, 360, active_rect=(left, top, active_w, active_h)
    )
    assert hx < -32000

    # Clicking outside the active pillarboxed region must raise ValueError (never silently clamp).
    with pytest.raises(ValueError, match="outside active display rect"):
        pixel_to_hid_abs(5, 180, 640, 360, active_rect=(left, top, active_w, active_h))

    # Centered dark window with bars on BOTH axes (e.g. 480x300 inside 640x360) must NOT trigger pillarbox.
    centered_win = Image.new("RGB", (640, 360), (10, 10, 10))
    for x in range(80, 560):
        for y in range(30, 330):
            centered_win.putpixel((x, y), (180, 180, 180))
    buf_centered = io.BytesIO()
    centered_win.save(buf_centered, format="JPEG", quality=90)
    assert detect_active_rect(buf_centered.getvalue()) == (0, 0, 640, 360)

    # 2. scroll_until_text finds target after 1 scroll + click_text miss returns fallback JPEG.
    frame_a = _sample_jpeg(320, 180, (20, 40, 60))
    frame_b = _sample_jpeg(320, 180, (80, 120, 160))
    scrolls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=frame_b if scrolls["n"] > 0 else frame_a)
        if request.url.path == "/api/hid/events/send_mouse_wheel":
            scrolls["n"] += 1
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"ok": True})

    class ScrollOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            if image_bytes == frame_b:
                return [TextElement("About", 0.99, 20, 100, 60, 24, 50, 112)]
            return [TextElement("Display", 0.99, 20, 20, 60, 24, 50, 32)]

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "scroll.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=ScrollOCR())  # type: ignore[arg-type]
            miss, fallback_img = await ctrl.click_text("NonExistentButton", wait_ms=0)
            assert miss["ok"] is False
            assert "NonExistentButton" in str(miss["error"])
            assert fallback_img is not None and "fallback_vision" in miss

            found, _ = await ctrl.scroll_until_text(
                "About", max_scrolls=3, step=3, click_after=True, verify="none"
            )
            assert found["found"] is True
            assert found["clicked"] is True
            assert found["scrolls"] == 1
            assert found["matched"] == "About"
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_stale_seconds_and_wait_for_boot_phase(tmp_path: Path) -> None:
    frame_post = _sample_jpeg(640, 360, (15, 15, 15))
    frame_login = _sample_jpeg(320, 180, (40, 80, 120))
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            calls["n"] += 1
            if calls["n"] <= 2:
                return httpx.Response(200, content=frame_post)
            if calls["n"] == 3:
                return httpx.Response(503, content=b"")
            return httpx.Response(200, content=frame_login)
        return httpx.Response(200, json={"ok": True})

    class BootOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            if image_bytes == frame_login:
                return [
                    TextElement("Sign in", 0.99, 10, 10, 60, 20, 40, 20),
                    TextElement("Password", 0.99, 10, 40, 70, 20, 45, 50),
                ]
            return [
                TextElement(
                    "Please press DEL or F2 to enter UEFI BIOS setting",
                    0.95,
                    10,
                    10,
                    250,
                    20,
                    135,
                    20,
                )
            ]

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "boot.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=BootOCR())  # type: ignore[arg-type]
            obs1, _ = await ctrl.observe(mode="ocr")
            assert obs1["stale_seconds"] == 0.0
            await asyncio.sleep(0.02)
            obs2, _ = await ctrl.observe(mode="ocr")
            assert obs2["stale_seconds"] > 0.0

            # wait_for_boot_phase tolerates 503 + resolution change (640x360 -> 320x180)
            # and detects login phase cleanly without false-matching POST text.
            res = await ctrl.wait_for_boot_phase("login", timeout_s=5, poll_ms=100)
            assert res["reached"] is True
            assert res["phase"] == "login"
            assert "320x180" in res["resolutions_seen"]
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_build_mcp_server_all_profiles(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> None:
        for profile in ("vision", "ocr", "hybrid", "full"):
            journal = RM10ActionJournal(tmp_path / f"{profile}.sqlite")
            backend = RM10Backend(
                RM10Config(host="192.0.2.10", password="secret"),
                transport=httpx.MockTransport(handler),
            )
            try:
                ctrl = RM10Controller(backend=backend, journal=journal)
                server = build_mcp_server(ctrl, profile=profile)
                tools = await server.list_tools()
                names = {t.name for t in tools}
                assert "reconcile_action" in names
                assert "release_all" in names
                if profile == "full":
                    assert "run_steps" in names
                    assert "wait_for_boot_phase" in names
                    assert len(names) == 14
            finally:
                await backend.aclose()
                journal.close()

    asyncio.run(scenario())


def test_round2_malformed_hid_json_is_uncertain_not_rejected(tmp_path: Path) -> None:
    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        return httpx.Response(
            200,
            content=b'{"ok": true',
            headers={"content-type": "application/json"},
        )

    class EmptyOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return []

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "malformed.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret", target_id="rm10-json"),
            transport=httpx.MockTransport(bad_json_handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=EmptyOCR())  # type: ignore[arg-type]
            res, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["KeyA"]},
                action_coro=backend.send_keys_direct(["KeyA"]),
                verify="none",
                wait_ms=0,
            )
            assert res["ok"] is False
            assert res["status"] == "uncertain"
            # Reconciliation gate MUST now block subsequent HID calls.
            blocked, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["KeyA"]},
                action_coro=backend.send_keys_direct(["KeyA"]),
                verify="none",
                wait_ms=0,
            )
            assert blocked["blocked_by_unresolved_journal"] is True
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_round2_isolated_negated_ocr_and_blocked_keys_env_and_typing(
    tmp_path: Path,
) -> None:
    # 1. Isolated negated / substring labels must NOT match strictly.
    neg_only = [
        TextElement("Do not save", 0.99, 10, 10, 100, 20, 60, 20),
        TextElement("Don't Save", 0.99, 10, 40, 100, 20, 60, 50),
        TextElement("Autosave", 0.99, 10, 70, 90, 20, 55, 80),
        TextElement("Unsaved changes", 0.99, 10, 100, 120, 20, 70, 110),
        TextElement("Reboot", 0.99, 10, 130, 80, 20, 50, 140),
    ]
    assert find_matching_elements(neg_only, "Save") == []
    assert find_matching_elements(neg_only, "Saved") == []
    assert find_matching_elements(neg_only, "Boot") == []
    # Explicit negated query still works.
    assert find_matching_elements(neg_only, "Do not save")[0].text == "Do not save"

    # 2. Env var parser reads BOTH COLLIDER_RM10_BLOCKED_KEYS and COLLIDER_RM10_SAFE_BIOS.
    assert parse_blocked_keys_from_env(
        {"COLLIDER_RM10_BLOCKED_KEYS": "F10, Delete"}
    ) == (
        "F10",
        "Delete",
    )
    assert parse_blocked_keys_from_env({"COLLIDER_RM10_SAFE_BIOS": "1"}) == ("F10",)
    assert parse_blocked_keys_from_env(
        {"COLLIDER_RM10_BLOCKED_KEYS": "Escape", "COLLIDER_RM10_SAFE_BIOS": "true"}
    ) == ("Escape", "F10")

    # 3. type_text_direct enforces blocked_keys BEFORE sending any HID event.
    hid_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path.startswith("/api/hid/"):
            hid_calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> None:
        backend = RM10Backend(
            RM10Config(
                host="192.0.2.10", password="secret", blocked_keys=("KeyA", "Enter")
            ),
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(PolicyError):
                await backend.type_text_direct("hello a", press_enter=False)
            with pytest.raises(PolicyError):
                await backend.type_text_direct("hello", press_enter=True)
            assert hid_calls == []
        finally:
            await backend.aclose()

    asyncio.run(scenario())


def test_round2_intermediate_wait_post_ocr_failure_and_atomic_journal(
    tmp_path: Path,
) -> None:
    # Existing parent dir permissions must NOT be clobbered by RM10ActionJournal.
    shared_dir = tmp_path / "existing_shared"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    db = shared_dir / "journal.sqlite"
    j1 = RM10ActionJournal(db)
    j2 = RM10ActionJournal(db)
    assert stat.S_IMODE(os.stat(shared_dir).st_mode) == 0o755

    # Atomic cross-connection admission: j2 cannot admit while j1 holds in_flight.
    a1, unres1 = j1.admit_intent(
        target_id="t1", tool="press_keys", params={}, before_frame_sha=None
    )
    assert a1 is not None and unres1 == []
    a2, unres2 = j2.admit_intent(
        target_id="t1", tool="press_keys", params={}, before_frame_sha=None
    )
    assert a2 is None and len(unres2) == 1
    j1.close()
    j2.close()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        return httpx.Response(200, json={"ok": True})

    class ExplodingOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            raise RuntimeError("simulated RapidOCR crash")

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "post_ocr.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(ok_handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=ExplodingOCR())  # type: ignore[arg-type]
            # 1. Intermediate wait_ms in run_steps is actually honored.
            t0 = time.monotonic()
            step_res, _ = await ctrl.run_steps(
                [
                    {"op": "press_keys", "keys": ["KeyA"], "wait_ms": 60},
                    {"op": "press_keys", "keys": ["KeyB"]},
                ],
                verify="none",
            )
            assert step_res["ok"] is True
            assert (time.monotonic() - t0) >= 0.05

            # 2. Post-action OCR failure returns ok=True + action_id + verification_error.
            res, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["Enter"]},
                action_coro=backend.send_keys_direct(["Enter"]),
                verify="ocr",
                wait_ms=0,
            )
            assert res["ok"] is True
            assert "action_id" in res
            assert "verification_error" in res
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())


def test_round3_live_owner_fencing_policy_error_readonly_and_ocr(
    tmp_path: Path,
) -> None:
    # 1. Curly apostrophe negation rejected, while "Run Setup" matches "Setup".
    ocr_els = [
        TextElement("Don\u2019t Save", 0.99, 10, 10, 100, 20, 60, 20),
        TextElement("Run Setup", 0.99, 10, 40, 100, 20, 60, 50),
    ]
    assert find_matching_elements(ocr_els, "Save") == []
    assert find_matching_elements(ocr_els, "Setup")[0].text == "Run Setup"

    # 2. Live-owner fencing: another live PID's in_flight row cannot be reconciled,
    #    and conditional record_outcome cannot overwrite a reconciled disposition.
    j = RM10ActionJournal(tmp_path / "fencing.sqlite")
    live_other_pid = os.getppid()
    if live_other_pid == os.getpid() or live_other_pid <= 0:
        live_other_pid = 1
    live_act = j.record_intent(
        target_id="t-fence",
        tool="type_text",
        params={},
        before_frame_sha=None,
        owner_pid=live_other_pid,
    )
    assert (
        j.reconcile(
            live_act,
            target_id="t-fence",
            disposition="confirmed_not_applied",
        )
        is False
    )
    # Dead PID's orphaned row CAN be reconciled, and late record_outcome cannot overwrite it.
    dead_act = j.record_intent(
        target_id="t-fence",
        tool="press_keys",
        params={},
        before_frame_sha=None,
        owner_pid=999_999_999,
    )
    assert (
        j.reconcile(
            dead_act,
            target_id="t-fence",
            disposition="abandoned",
            note="dead owner",
        )
        is True
    )
    assert j.record_outcome(dead_act, status="acknowledged") is False
    j.close()

    # 3. Post-dispatch PermissionError is uncertain (NOT rejected) & read_only server has no HID tools.
    def perm_err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True, "result": {"token": "tok-1"}})
        if request.url.path == "/streamer/snapshot":
            return httpx.Response(200, content=_sample_jpeg())
        raise PermissionError("simulated post-dispatch OS permission error")

    class EmptyOCR:
        def extract(self, image_bytes: bytes, **kwargs: Any) -> list[TextElement]:
            return []

    async def scenario() -> None:
        journal = RM10ActionJournal(tmp_path / "perm.sqlite")
        backend = RM10Backend(
            RM10Config(host="192.0.2.10", password="secret"),
            transport=httpx.MockTransport(perm_err_handler),
        )
        try:
            ctrl = RM10Controller(backend=backend, journal=journal, ocr=EmptyOCR())  # type: ignore[arg-type]
            res, _ = await ctrl.run_journaled_action(
                tool="press_keys",
                params={"keys": ["F7"]},
                action_coro=backend.send_keys_direct(["F7"]),
                verify="none",
                wait_ms=0,
            )
            assert res["ok"] is False and res["status"] == "uncertain"

            ro_server = build_mcp_server(ctrl, profile="full", read_only=True)
            ro_names = {t.name for t in await ro_server.list_tools()}
            assert ro_names == {"observe", "find_text", "verify_text", "journal_status"}

            # Out-of-range scroll delta raises PreDispatchError -> rejected (never poisons gate).
            oob_scroll, _ = await ctrl.run_journaled_action(
                tool="scroll",
                params={"delta_y": 999},
                action_coro=backend.scroll_direct(999, 0),
                verify="none",
                wait_ms=0,
                allow_when_unresolved=True,
            )
            assert oob_scroll["ok"] is False and oob_scroll["status"] == "rejected"
        finally:
            await backend.aclose()
            journal.close()

    asyncio.run(scenario())
