"""Collider KVM hybrid OCR/vision + durable-journal stdio MCP server for GL-RM10.

Hardened architecture:
- Durable SQLite WAL intent journal with 0700/0600 permissions, target-scoped
  queries, and an enforced reconciliation gate: unresolved `in_flight`/`uncertain`
  actions block new HID input until explicitly resolved via `reconcile_action`.
- Unified key policy (e.g. `COLLIDER_RM10_SAFE_BIOS=1` blocks F10 across ALL paths).
- Upfront Pydantic validation for `run_steps` macros before dispatching step 0.
- Controller-level asyncio.Lock serializing observe -> decide -> act.
- Sanitized error strings (zero session tokens or query strings in logs/journal).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from collider_kvm.backends.rm10 import (
    PreDispatchError,
    RawFrame,
    RM10Backend,
    RM10Config,
    sanitize_error,
)
from collider_kvm.vision.ocr import (
    LocalOCREngine,
    TextElement,
    compute_dirty_bbox,
    encode_jpeg,
    encode_roi_crop,
    find_matching_elements,
)

VerifyMode = Literal["diff", "ocr", "vision", "none"]
ObserveMode = Literal["ocr", "vision", "both"]
AblationProfile = Literal["full", "hybrid", "ocr", "vision"]
BootPhase = Literal["bios", "grub", "login", "text"]
ReconcileDisposition = Literal[
    "confirmed_applied", "confirmed_not_applied", "abandoned"
]

LOW_CONFIDENCE_THRESHOLD = 0.85


# ---- Strict upfront Pydantic schemas for run_steps ----


class _StepBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class WaitMsStep(_StepBase):
    op: Literal["wait_ms"]
    ms: int = Field(default=300, ge=0, le=10_000)


class WaitForTextStep(_StepBase):
    op: Literal["wait_for_text"]
    text: str = Field(min_length=1, max_length=256)
    timeout_ms: int = Field(default=2500, ge=100, le=15_000)
    include_crop: bool = False
    fuzzy: bool = False


class PressKeysStep(_StepBase):
    op: Literal["press_keys"]
    keys: list[str] = Field(min_length=1, max_length=6)
    hold_ms: int = Field(default=50, ge=0, le=10_000)
    wait_ms: int = Field(default=0, ge=0, le=10_000)


class TypeTextStep(_StepBase):
    op: Literal["type_text"]
    text: str = Field(min_length=1, max_length=2000)
    press_enter: bool = False
    wait_ms: int = Field(default=0, ge=0, le=10_000)


class ClickTextStep(_StepBase):
    op: Literal["click_text"]
    query: str = Field(min_length=1, max_length=256)
    button: Literal["left", "right", "middle"] = "left"
    double: bool = False
    fuzzy: bool = False
    wait_ms: int = Field(default=0, ge=0, le=10_000)


class ClickAtStep(_StepBase):
    op: Literal["click_at"]
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    button: Literal["left", "right", "middle"] = "left"
    double: bool = False
    wait_ms: int = Field(default=0, ge=0, le=10_000)


class ScrollStep(_StepBase):
    op: Literal["scroll"]
    delta_y: int = Field(default=0, ge=-100, le=100)
    delta_x: int = Field(default=0, ge=-100, le=100)
    x: int | None = Field(default=None, ge=0)
    y: int | None = Field(default=None, ge=0)
    wait_ms: int = Field(default=0, ge=0, le=10_000)


class ScrollUntilTextStep(_StepBase):
    op: Literal["scroll_until_text"]
    query: str = Field(min_length=1, max_length=256)
    direction: Literal["down", "up"] = "down"
    max_scrolls: int = Field(default=8, ge=1, le=15)
    step: int = Field(default=12, ge=1, le=50)
    x: int | None = Field(default=None, ge=0)
    y: int | None = Field(default=None, ge=0)
    click_after: bool = False
    fuzzy: bool = False


MacroStep = Annotated[
    WaitMsStep
    | WaitForTextStep
    | PressKeysStep
    | TypeTextStep
    | ClickTextStep
    | ClickAtStep
    | ScrollStep
    | ScrollUntilTextStep,
    Field(discriminator="op"),
]

_STEP_LIST_ADAPTER: TypeAdapter[list[MacroStep]] = TypeAdapter(list[MacroStep])


class RM10ActionJournal:
    """Durable SQLite WAL intent journal with target-scoped queries & 0600 permissions."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        parent_existed = db_path.parent.exists()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not parent_existed:
            try:
                os.chmod(db_path.parent, 0o700)
            except OSError:
                pass
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=10.0)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=FULL;")
        for p in (
            db_path,
            Path(f"{db_path}-wal"),
            Path(f"{db_path}-shm"),
        ):
            if p.exists():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rm10_actions (
                action_id TEXT PRIMARY KEY,
                target_id TEXT NOT NULL,
                tool TEXT NOT NULL,
                params_json TEXT NOT NULL,
                status TEXT NOT NULL,
                before_frame_sha TEXT,
                after_frame_sha TEXT,
                frame_changed INTEGER,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                elapsed_ms INTEGER,
                error TEXT,
                owner_pid INTEGER
            )
            """
        )
        cols = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(rm10_actions)").fetchall()
        }
        if "owner_pid" not in cols:
            self._conn.execute("ALTER TABLE rm10_actions ADD COLUMN owner_pid INTEGER")

    @staticmethod
    def _is_pid_alive(pid: int | None) -> bool:
        if pid is None or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def admit_intent(
        self,
        *,
        target_id: str,
        tool: str,
        params: dict[str, Any],
        before_frame_sha: str | None,
        allow_when_unresolved: bool = False,
        owner_pid: int | None = None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Atomically check the reconciliation gate and insert an in_flight intent.

        Uses SQLite `BEGIN IMMEDIATE` so concurrent MCP processes sharing a journal
        cannot race past the gate for the same target.
        """
        action_id = f"act-{uuid.uuid4().hex[:12]}"
        pid = os.getpid() if owner_pid is None else owner_pid
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if not allow_when_unresolved:
                rows = self._conn.execute(
                    """
                    SELECT action_id, target_id, tool, status, before_frame_sha, started_at, error
                    FROM rm10_actions
                    WHERE target_id = ? AND status IN ('in_flight', 'uncertain')
                    ORDER BY started_at DESC
                    """,
                    (target_id,),
                ).fetchall()
                if rows:
                    self._conn.execute("ROLLBACK")
                    unresolved = [
                        {
                            "action_id": r[0],
                            "target_id": r[1],
                            "tool": r[2],
                            "status": r[3],
                            "before_sha": r[4][:10] if r[4] else None,
                            "started_at": r[5],
                            "error": r[6],
                        }
                        for r in rows
                    ]
                    return None, unresolved

            self._conn.execute(
                """
                INSERT INTO rm10_actions (
                    action_id, target_id, tool, params_json, status,
                    before_frame_sha, started_at, owner_pid
                ) VALUES (?, ?, ?, ?, 'in_flight', ?, ?, ?)
                """,
                (
                    action_id,
                    target_id,
                    tool,
                    json.dumps(params, separators=(",", ":")),
                    before_frame_sha,
                    datetime.now(UTC).isoformat(),
                    pid,
                ),
            )
            self._conn.execute("COMMIT")
            return action_id, []
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def record_intent(
        self,
        *,
        target_id: str,
        tool: str,
        params: dict[str, Any],
        before_frame_sha: str | None,
        owner_pid: int | None = None,
    ) -> str:
        action_id, _ = self.admit_intent(
            target_id=target_id,
            tool=tool,
            params=params,
            before_frame_sha=before_frame_sha,
            allow_when_unresolved=True,
            owner_pid=owner_pid,
        )
        assert action_id is not None
        return action_id

    def record_outcome(
        self,
        action_id: str,
        *,
        status: Literal[
            "acknowledged",
            "uncertain",
            "rejected",
            "confirmed_applied",
            "confirmed_not_applied",
            "abandoned",
        ],
        after_frame_sha: str | None = None,
        frame_changed: bool | None = None,
        elapsed_ms: int | None = None,
        error: str | None = None,
    ) -> bool:
        cur = self._conn.execute(
            """
            UPDATE rm10_actions
               SET status = ?,
                   after_frame_sha = COALESCE(?, after_frame_sha),
                   frame_changed = COALESCE(?, frame_changed),
                   finished_at = ?,
                   elapsed_ms = COALESCE(?, elapsed_ms),
                   error = ?
             WHERE action_id = ?
               AND status = 'in_flight'
            """,
            (
                status,
                after_frame_sha,
                None if frame_changed is None else int(frame_changed),
                datetime.now(UTC).isoformat(),
                elapsed_ms,
                error,
                action_id,
            ),
        )
        return cur.rowcount > 0

    def reconcile(
        self,
        action_id: str,
        *,
        target_id: str,
        disposition: ReconcileDisposition,
        note: str = "",
    ) -> bool:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                """
                SELECT status, owner_pid
                  FROM rm10_actions
                 WHERE action_id = ? AND target_id = ?
                """,
                (action_id, target_id),
            ).fetchone()
            if row is None or row[0] not in ("in_flight", "uncertain"):
                self._conn.execute("ROLLBACK")
                return False
            row_status, owner_pid = row[0], row[1]
            # Refuse reconciling another live process's active in_flight action.
            if (
                row_status == "in_flight"
                and owner_pid is not None
                and int(owner_pid) != os.getpid()
                and self._is_pid_alive(int(owner_pid))
            ):
                self._conn.execute("ROLLBACK")
                return False

            cur = self._conn.execute(
                """
                UPDATE rm10_actions
                   SET status = ?,
                       finished_at = ?,
                       error = CASE WHEN ? != '' THEN ? ELSE error END
                 WHERE action_id = ?
                   AND target_id = ?
                   AND status IN ('in_flight', 'uncertain')
                """,
                (
                    disposition,
                    datetime.now(UTC).isoformat(),
                    note,
                    note,
                    action_id,
                    target_id,
                ),
            )
            self._conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def recent(
        self, limit: int = 10, *, target_id: str | None = None
    ) -> list[dict[str, Any]]:
        if target_id is not None:
            rows = self._conn.execute(
                """
                SELECT action_id, tool, status, before_frame_sha, after_frame_sha,
                       frame_changed, started_at, elapsed_ms, error
                  FROM rm10_actions
                 WHERE target_id = ?
                 ORDER BY rowid DESC
                 LIMIT ?
                """,
                (target_id, max(1, min(100, limit))),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT action_id, tool, status, before_frame_sha, after_frame_sha,
                       frame_changed, started_at, elapsed_ms, error
                  FROM rm10_actions
                 ORDER BY rowid DESC
                 LIMIT ?
                """,
                (max(1, min(100, limit)),),
            ).fetchall()
        return [
            {
                "action_id": r[0],
                "tool": r[1],
                "status": r[2],
                "before_sha": r[3][:10] if r[3] else None,
                "after_sha": r[4][:10] if r[4] else None,
                "frame_changed": None if r[5] is None else bool(r[5]),
                "started_at": r[6],
                "elapsed_ms": r[7],
                "error": r[8],
            }
            for r in rows
        ]

    def uncertain_or_inflight(
        self, *, target_id: str | None = None
    ) -> list[dict[str, Any]]:
        if target_id is not None:
            rows = self._conn.execute(
                """
                SELECT action_id, tool, status, started_at, error
                  FROM rm10_actions
                 WHERE target_id = ?
                   AND status IN ('in_flight', 'uncertain')
                 ORDER BY rowid DESC
                 LIMIT 10
                """,
                (target_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT action_id, tool, status, started_at, error
                  FROM rm10_actions
                 WHERE status IN ('in_flight', 'uncertain')
                 ORDER BY rowid DESC
                 LIMIT 10
                """
            ).fetchall()
        return [
            {
                "action_id": r[0],
                "tool": r[1],
                "status": r[2],
                "started_at": r[3],
                "error": r[4],
            }
            for r in rows
        ]

    def close(self) -> None:
        self._conn.close()


def _format_elements_compact(elements: list[TextElement]) -> list[str]:
    """Ultra-compact 'text @ (cx,cy)' lines to minimize LLM token consumption."""
    return [f"{el.text} @ ({el.cx},{el.cy})" for el in elements[:120]]


def _detect_screen_hint(elements: list[TextElement]) -> str | None:
    joined = " ".join(el.text.lower() for el in elements)
    if "enter your pin" in joined or (
        "password" in joined and ("not listed?" in joined or "sign in" in joined)
    ):
        return "lock_screen"
    return None


class RM10Controller:
    """Serialized, journal-gated controller backing the RM10 MCP tools."""

    def __init__(
        self,
        backend: RM10Backend,
        journal: RM10ActionJournal,
        ocr: LocalOCREngine | None = None,
    ) -> None:
        self.backend = backend
        self.journal = journal
        self.ocr = ocr or LocalOCREngine()
        self._op_lock = asyncio.Lock()
        self._last_frame: RawFrame | None = None
        self._last_elements: list[TextElement] = []
        self._last_unique_sha: str | None = None
        self._last_frame_changed_at: float = time.monotonic()

    def _record_frame_liveness(self, frame: RawFrame) -> float:
        now = time.monotonic()
        if self._last_unique_sha is None or frame.sha256 != self._last_unique_sha:
            self._last_unique_sha = frame.sha256
            self._last_frame_changed_at = now
            return 0.0
        return round(now - self._last_frame_changed_at, 2)

    async def _capture_and_ocr(
        self, *, region: tuple[int, int, int, int] | None = None
    ) -> tuple[RawFrame, list[TextElement]]:
        frame = await self.backend.capture_frame()
        self._record_frame_liveness(frame)
        elements = await asyncio.to_thread(
            self.ocr.extract, frame.jpeg_bytes, region=region
        )
        if region is None:
            self._last_frame = frame
            self._last_elements = elements
        return frame, elements

    async def _wait_for_frame_settle(
        self,
        *,
        before_sha: str | None,
        max_wait_ms: int = 900,
        poll_ms: int = 80,
        settle_ms: int = 110,
    ) -> tuple[RawFrame, bool]:
        if max_wait_ms <= 0:
            frame = await self.backend.capture_frame()
            self._record_frame_liveness(frame)
            return frame, (before_sha is not None and frame.sha256 != before_sha)

        deadline = time.monotonic() + (max_wait_ms / 1000.0)
        frame = await self.backend.capture_frame()
        self._record_frame_liveness(frame)
        changed = before_sha is not None and frame.sha256 != before_sha
        while not changed and time.monotonic() < deadline:
            await asyncio.sleep(poll_ms / 1000.0)
            frame = await self.backend.capture_frame()
            self._record_frame_liveness(frame)
            changed = before_sha is not None and frame.sha256 != before_sha

        if changed and settle_ms > 0:
            for _ in range(3):
                await asyncio.sleep(settle_ms / 1000.0)
                next_frame = await self.backend.capture_frame()
                self._record_frame_liveness(next_frame)
                if next_frame.sha256 == frame.sha256:
                    frame = next_frame
                    break
                frame = next_frame
        return frame, changed

    async def observe(
        self,
        *,
        mode: ObserveMode = "ocr",
        region: tuple[int, int, int, int] | None = None,
        max_width: int = 1280,
    ) -> tuple[dict[str, Any], bytes | None]:
        async with self._op_lock:
            frame = await self.backend.capture_frame()
            stale_s = self._record_frame_liveness(frame)
            payload: dict[str, Any] = {
                "width": frame.width,
                "height": frame.height,
                "active_rect": list(frame.active_rect),
                "frame_sha": frame.sha256[:12],
                "stale_seconds": stale_s,
            }
            image_bytes: bytes | None = None

            if mode in ("ocr", "both"):
                elements = await asyncio.to_thread(
                    self.ocr.extract, frame.jpeg_bytes, region=region
                )
                if region is None:
                    self._last_frame = frame
                    self._last_elements = elements
                payload["lines"] = _format_elements_compact(elements)
                payload["line_count"] = len(elements)
                hint = _detect_screen_hint(elements)
                if hint is not None:
                    payload["screen_hint"] = hint
            else:
                self._last_frame = frame

            if mode in ("vision", "both"):
                image_bytes, out_w, out_h = await asyncio.to_thread(
                    encode_jpeg, frame.jpeg_bytes, max_width=max_width, region=region
                )
                payload["image_size"] = [out_w, out_h]
                if region is None and out_w > 0 and out_h > 0:
                    payload["scale_to_native"] = [
                        round(frame.width / out_w, 4),
                        round(frame.height / out_h, 4),
                    ]

            return payload, image_bytes

    async def find_text(
        self, query: str, *, crop_if_low_conf: bool = True, fuzzy: bool = True
    ) -> tuple[dict[str, Any], bytes | None]:
        async with self._op_lock:
            frame, elements = await self._capture_and_ocr()
            matches = find_matching_elements(elements, query, fuzzy=fuzzy)
            if not matches:
                return {
                    "found": False,
                    "query": query,
                    "frame_sha": frame.sha256[:12],
                }, None

            best = matches[0]
            image_bytes: bytes | None = None
            payload: dict[str, Any] = {
                "found": True,
                "query": query,
                "matches": [
                    {
                        "text": m.text,
                        "cx": m.cx,
                        "cy": m.cy,
                        "conf": round(m.confidence, 2),
                    }
                    for m in matches[:5]
                ],
                "frame_sha": frame.sha256[:12],
            }
            if crop_if_low_conf and best.confidence < LOW_CONFIDENCE_THRESHOLD:
                image_bytes, cw, ch = await asyncio.to_thread(
                    encode_roi_crop, frame.jpeg_bytes, best
                )
                payload["auto_roi_crop"] = [cw, ch]
            return payload, image_bytes

    async def verify_text(
        self,
        expected: str,
        *,
        timeout_ms: int = 2000,
        poll_ms: int = 250,
        include_crop: bool = False,
        fuzzy: bool = False,
    ) -> tuple[dict[str, Any], bytes | None]:
        async with self._op_lock:
            return await self._verify_text_locked(
                expected,
                timeout_ms=timeout_ms,
                poll_ms=poll_ms,
                include_crop=include_crop,
                fuzzy=fuzzy,
            )

    async def _verify_text_locked(
        self,
        expected: str,
        *,
        timeout_ms: int = 2000,
        poll_ms: int = 250,
        include_crop: bool = False,
        fuzzy: bool = False,
    ) -> tuple[dict[str, Any], bytes | None]:
        t0 = time.monotonic()
        deadline = t0 + max(0, min(15_000, timeout_ms)) / 1000.0
        while True:
            frame, elements = await self._capture_and_ocr()
            matches = find_matching_elements(elements, expected, fuzzy=fuzzy)
            if matches:
                best = matches[0]
                elapsed_ms = round((time.monotonic() - t0) * 1000)
                img: bytes | None = None
                payload: dict[str, Any] = {
                    "found": True,
                    "expected": expected,
                    "matched": best.text,
                    "cx": best.cx,
                    "cy": best.cy,
                    "conf": round(best.confidence, 2),
                    "elapsed_ms": elapsed_ms,
                }
                if include_crop or best.confidence < LOW_CONFIDENCE_THRESHOLD:
                    img, cw, ch = await asyncio.to_thread(
                        encode_roi_crop, frame.jpeg_bytes, best
                    )
                    payload["roi_crop"] = [cw, ch]
                return payload, img
            if time.monotonic() >= deadline:
                elapsed_ms = round((time.monotonic() - t0) * 1000)
                return {
                    "found": False,
                    "expected": expected,
                    "elapsed_ms": elapsed_ms,
                    "visible_sample": _format_elements_compact(elements)[:25],
                }, None
            await asyncio.sleep(poll_ms / 1000.0)

    async def _post_action_verify(
        self,
        *,
        action_id: str,
        before_frame: RawFrame | None,
        verify: VerifyMode,
        wait_ms: int,
        t0: float,
    ) -> tuple[dict[str, Any], bytes | None]:
        bounded_wait_ms = max(0, min(15_000, wait_ms))
        if verify == "none":
            if bounded_wait_ms > 0:
                await asyncio.sleep(bounded_wait_ms / 1000.0)
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            self.journal.record_outcome(
                action_id, status="acknowledged", elapsed_ms=elapsed_ms
            )
            return {"ok": True, "action_id": action_id, "elapsed_ms": elapsed_ms}, None

        before_sha = before_frame.sha256 if before_frame is not None else None
        try:
            frame, changed = await self._wait_for_frame_settle(
                before_sha=before_sha,
                max_wait_ms=bounded_wait_ms,
            )
        except Exception as exc:
            # HID succeeded; only post-action observation failed. Record acknowledged
            # so we do NOT leave the row stuck in_flight or trigger blind replay.
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            err_msg = f"post_verify_failed: {sanitize_error(exc)}"
            self.journal.record_outcome(
                action_id,
                status="acknowledged",
                elapsed_ms=elapsed_ms,
                error=err_msg,
            )
            return {
                "ok": True,
                "action_id": action_id,
                "verification_error": err_msg,
                "elapsed_ms": elapsed_ms,
            }, None

        elapsed_ms = round((time.monotonic() - t0) * 1000)
        self.journal.record_outcome(
            action_id,
            status="acknowledged",
            after_frame_sha=frame.sha256,
            frame_changed=changed,
            elapsed_ms=elapsed_ms,
        )

        result: dict[str, Any] = {
            "ok": True,
            "action_id": action_id,
            "frame_sha": frame.sha256[:12],
            "frame_changed": changed,
            "elapsed_ms": elapsed_ms,
        }
        image_bytes: bytes | None = None

        try:
            if verify == "vision":
                self._last_frame = frame
                image_bytes, out_w, out_h = await asyncio.to_thread(
                    encode_jpeg, frame.jpeg_bytes, max_width=1280
                )
                result["image_size"] = [out_w, out_h]
            elif verify == "ocr":
                after_elements = await asyncio.to_thread(
                    self.ocr.extract, frame.jpeg_bytes
                )
                self._last_frame = frame
                self._last_elements = after_elements
                result["lines"] = _format_elements_compact(after_elements)
            elif verify == "diff":
                dirty_box: tuple[int, int, int, int] | None = None
                if before_frame is not None and changed:
                    dirty_box = await asyncio.to_thread(
                        compute_dirty_bbox, before_frame.jpeg_bytes, frame.jpeg_bytes
                    )
                used_dirty = False
                if dirty_box is not None:
                    dirty_elements = await asyncio.to_thread(
                        self.ocr.extract, frame.jpeg_bytes, region=dirty_box
                    )
                    if len(dirty_elements) >= 2:
                        self._last_frame = frame
                        result["dirty_region"] = list(dirty_box)
                        result["visible_in_changed_region"] = _format_elements_compact(
                            dirty_elements
                        )[:40]
                        used_dirty = True
                if not used_dirty:
                    after_elements = await asyncio.to_thread(
                        self.ocr.extract, frame.jpeg_bytes
                    )
                    self._last_frame = frame
                    self._last_elements = after_elements
                    result["escalated_to_ocr"] = True
                    result["lines"] = _format_elements_compact(after_elements)
        except Exception as exc:
            result["verification_error"] = (
                f"post_verify_processing_failed: {sanitize_error(exc)}"
            )

        return result, image_bytes

    async def run_journaled_action(
        self,
        *,
        tool: str,
        params: dict[str, Any],
        action_coro: Any,
        verify: VerifyMode,
        wait_ms: int,
        before_frame: RawFrame | None = None,
        allow_when_unresolved: bool = False,
    ) -> tuple[dict[str, Any], bytes | None]:
        async with self._op_lock:
            return await self._run_journaled_action_locked(
                tool=tool,
                params=params,
                action_coro=action_coro,
                verify=verify,
                wait_ms=wait_ms,
                before_frame=before_frame,
                allow_when_unresolved=allow_when_unresolved,
            )

    async def _run_journaled_action_locked(
        self,
        *,
        tool: str,
        params: dict[str, Any],
        action_coro: Any,
        verify: VerifyMode,
        wait_ms: int,
        before_frame: RawFrame | None = None,
        allow_when_unresolved: bool = False,
    ) -> tuple[dict[str, Any], bytes | None]:
        status = await self.backend.status()
        t0 = time.monotonic()
        bf = before_frame or self._last_frame
        before_sha = bf.sha256 if bf is not None else None

        action_id, unresolved = self.journal.admit_intent(
            target_id=status.target_id,
            tool=tool,
            params=params,
            before_frame_sha=before_sha,
            allow_when_unresolved=allow_when_unresolved,
        )
        if action_id is None:
            action_coro.close()
            return {
                "ok": False,
                "blocked_by_unresolved_journal": True,
                "unresolved": unresolved,
                "guidance": (
                    "Unresolved in_flight/uncertain action(s) exist for this target. "
                    "Call observe() and then reconcile_action(action_id, disposition) "
                    "before dispatching new input."
                ),
            }, None

        try:
            await action_coro
        except PreDispatchError as exc:
            # Explicit pre-dispatch validation or policy rejection: no HID event was sent.
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            err_msg = sanitize_error(exc)
            self.journal.record_outcome(
                action_id,
                status="rejected",
                elapsed_ms=elapsed_ms,
                error=err_msg,
            )
            return {
                "ok": False,
                "action_id": action_id,
                "status": "rejected",
                "error": err_msg,
            }, None
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            err_msg = sanitize_error(exc)
            self.journal.record_outcome(
                action_id,
                status="uncertain",
                elapsed_ms=elapsed_ms,
                error=err_msg,
            )
            return {
                "ok": False,
                "action_id": action_id,
                "status": "uncertain",
                "error": err_msg,
                "guidance": (
                    "Outcome is uncertain; call observe() and reconcile_action() "
                    "before retrying."
                ),
            }, None

        return await self._post_action_verify(
            action_id=action_id,
            before_frame=bf,
            verify=verify,
            wait_ms=wait_ms,
            t0=t0,
        )

    async def reconcile_action(
        self, action_id: str, disposition: ReconcileDisposition, note: str = ""
    ) -> dict[str, Any]:
        async with self._op_lock:
            status = await self.backend.status()
            updated = self.journal.reconcile(
                action_id,
                target_id=status.target_id,
                disposition=disposition,
                note=note,
            )
            return {
                "ok": updated,
                "action_id": action_id,
                "disposition": disposition,
                "remaining_unresolved": len(
                    self.journal.uncertain_or_inflight(target_id=status.target_id)
                ),
            }

    async def click_text(
        self,
        query: str,
        *,
        button: str = "left",
        double: bool = False,
        occurrence: int = 0,
        fuzzy: bool = False,
        verify: VerifyMode = "diff",
        wait_ms: int = 800,
    ) -> tuple[dict[str, Any], bytes | None]:
        async with self._op_lock:
            return await self._click_text_locked(
                query,
                button=button,
                double=double,
                occurrence=occurrence,
                fuzzy=fuzzy,
                verify=verify,
                wait_ms=wait_ms,
            )

    async def _click_text_locked(
        self,
        query: str,
        *,
        button: str = "left",
        double: bool = False,
        occurrence: int = 0,
        fuzzy: bool = False,
        verify: VerifyMode = "diff",
        wait_ms: int = 800,
    ) -> tuple[dict[str, Any], bytes | None]:
        frame, elements = await self._capture_and_ocr()
        matches = find_matching_elements(elements, query, fuzzy=fuzzy)
        if not matches:
            fallback_img, fw, fh = await asyncio.to_thread(
                encode_jpeg, frame.jpeg_bytes, max_width=1024
            )
            return {
                "ok": False,
                "error": f"Text {query!r} not found on screen",
                "fallback_vision": [fw, fh],
                "visible_lines": _format_elements_compact(elements)[:30],
            }, fallback_img
        if occurrence < 0 or occurrence >= len(matches):
            return {
                "ok": False,
                "error": f"occurrence={occurrence} out of range (found {len(matches)} matches)",
                "matches": [m.to_compact() for m in matches[:5]],
            }, None
        target = matches[occurrence]
        result, img = await self._run_journaled_action_locked(
            tool="click_text",
            params={
                "query": query,
                "x": target.cx,
                "y": target.cy,
                "button": button,
                "double": double,
            },
            action_coro=self.backend.click_direct(
                target.cx,
                target.cy,
                button=button,
                double=double,
                geometry=(frame.width, frame.height),
                active_rect=frame.active_rect,
            ),
            verify=verify,
            wait_ms=wait_ms,
            before_frame=frame,
        )
        key_name = "clicked" if result.get("ok") else "requested_target"
        result[key_name] = {"text": target.text, "x": target.cx, "y": target.cy}
        return result, img

    async def scroll_until_text(
        self,
        query: str,
        *,
        direction: Literal["down", "up"] = "down",
        max_scrolls: int = 8,
        step: int = 12,
        x: int | None = None,
        y: int | None = None,
        click_after: bool = False,
        fuzzy: bool = False,
        verify: VerifyMode = "diff",
    ) -> tuple[dict[str, Any], bytes | None]:
        async with self._op_lock:
            return await self._scroll_until_text_locked(
                query,
                direction=direction,
                max_scrolls=max_scrolls,
                step=step,
                x=x,
                y=y,
                click_after=click_after,
                fuzzy=fuzzy,
                verify=verify,
            )

    async def _scroll_until_text_locked(
        self,
        query: str,
        *,
        direction: Literal["down", "up"] = "down",
        max_scrolls: int = 8,
        step: int = 12,
        x: int | None = None,
        y: int | None = None,
        click_after: bool = False,
        fuzzy: bool = False,
        verify: VerifyMode = "diff",
    ) -> tuple[dict[str, Any], bytes | None]:
        t0 = time.monotonic()
        delta_y = abs(step) if direction == "down" else -abs(step)
        frame, elements = await self._capture_and_ocr()

        async def _finish_hit(
            best: TextElement, scrolls_done: int, cur_frame: RawFrame
        ) -> tuple[dict[str, Any], bytes | None]:
            if not click_after:
                return {
                    "found": True,
                    "scrolls": scrolls_done,
                    "matched": best.text,
                    "cx": best.cx,
                    "cy": best.cy,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000),
                }, None
            click_res, click_img = await self._run_journaled_action_locked(
                tool="scroll_until_text:click",
                params={"query": query, "x": best.cx, "y": best.cy},
                action_coro=self.backend.click_direct(
                    best.cx,
                    best.cy,
                    button="left",
                    geometry=(cur_frame.width, cur_frame.height),
                    active_rect=cur_frame.active_rect,
                ),
                verify=verify,
                wait_ms=800,
                before_frame=cur_frame,
            )
            return {
                "found": True,
                "clicked": bool(click_res.get("ok")),
                "scrolls": scrolls_done,
                "matched": best.text,
                "cx": best.cx,
                "cy": best.cy,
                **click_res,
            }, click_img

        matches = find_matching_elements(elements, query, fuzzy=fuzzy)
        if matches:
            return await _finish_hit(matches[0], 0, frame)

        scrolls_done = 0
        scroll_x = frame.width * 3 // 5 if (x is None and y is None) else x
        scroll_y = frame.height // 2 if (x is None and y is None) else y
        for _ in range(max(1, min(15, max_scrolls))):
            prev_sha = frame.sha256
            res, _ = await self._run_journaled_action_locked(
                tool="scroll_until_text",
                params={
                    "query": query,
                    "delta_y": delta_y,
                    "x": scroll_x,
                    "y": scroll_y,
                },
                action_coro=self.backend.scroll_direct(
                    delta_y, 0, x=scroll_x, y=scroll_y
                ),
                verify="none",
                wait_ms=0,
                before_frame=frame,
            )
            if not res.get("ok"):
                return {
                    "found": False,
                    "scrolls": scrolls_done,
                    "error": res.get("error", "scroll failed"),
                    **(
                        {"blocked_by_unresolved_journal": True}
                        if res.get("blocked_by_unresolved_journal")
                        else {}
                    ),
                }, None
            scrolls_done += 1
            frame, changed = await self._wait_for_frame_settle(
                before_sha=prev_sha, max_wait_ms=500, settle_ms=80
            )
            elements = await asyncio.to_thread(self.ocr.extract, frame.jpeg_bytes)
            self._last_frame = frame
            self._last_elements = elements
            matches = find_matching_elements(elements, query, fuzzy=fuzzy)
            if matches:
                return await _finish_hit(matches[0], scrolls_done, frame)
            if not changed:
                break

        return {
            "found": False,
            "scrolls": scrolls_done,
            "elapsed_ms": round((time.monotonic() - t0) * 1000),
            "visible_sample": _format_elements_compact(elements)[:25],
        }, None

    async def wait_for_boot_phase(
        self,
        phase: BootPhase,
        *,
        text: str = "",
        timeout_s: int = 60,
        poll_ms: int = 500,
        press_key_while_waiting: str | None = None,
    ) -> dict[str, Any]:
        """Host-side boot watcher across resolution switches and stale-frame windows.

        Inspects the screen BEFORE tapping any key, routes any key taps through the
        journaled dispatch & key policy boundary, and only catches transport errors.
        """
        async with self._op_lock:
            t0 = time.monotonic()
            deadline = t0 + max(1, min(180, timeout_s))
            resolutions_seen: list[str] = []
            last_elements: list[TextElement] = []
            stale_s = 0.0

            bounded_poll_ms = max(100, min(5000, poll_ms))
            # Phase-specific markers (avoid generic POST hints like "press DEL to enter BIOS").
            phase_markers: dict[str, tuple[str, ...]] = {
                "bios": (
                    "uefi bios utility",
                    "ez mode",
                    "ezmode",
                    "advanced mode",
                    "setup utility",
                    "aptio setup",
                ),
                "grub": ("gnu grub", "advanced options for"),
                "login": (
                    "enter your pin",
                    "not listed?",
                ),
            }

            while True:
                capture_ok = False
                try:
                    frame = await self.backend.capture_frame()
                    stale_s = self._record_frame_liveness(frame)
                    res_str = f"{frame.width}x{frame.height}"
                    if not resolutions_seen or resolutions_seen[-1] != res_str:
                        resolutions_seen.append(res_str)
                    elements = await asyncio.to_thread(
                        self.ocr.extract, frame.jpeg_bytes
                    )
                    self._last_frame = frame
                    self._last_elements = elements
                    last_elements = elements
                    capture_ok = True

                    matched = False
                    if phase == "text":
                        matched = bool(
                            text.strip()
                            and find_matching_elements(elements, text, fuzzy=False)
                        )
                    else:
                        joined = " ".join(e.text.lower() for e in elements)
                        compact = joined.replace(" ", "")
                        markers = phase_markers[phase]
                        matched = any(
                            m in joined or m.replace(" ", "") in compact
                            for m in markers
                        ) or (
                            phase == "login"
                            and "password" in joined
                            and ("sign in" in joined or "ubuntu" in joined)
                        )
                    if matched:
                        return {
                            "reached": True,
                            "phase": phase,
                            "elapsed_s": round(time.monotonic() - t0, 2),
                            "resolutions_seen": resolutions_seen,
                            "stale_seconds": stale_s,
                            "lines_sample": _format_elements_compact(elements)[:25],
                        }
                except (RuntimeError, httpx.HTTPError, OSError) as exc:
                    if "login" in str(exc).lower():
                        return {
                            "reached": False,
                            "phase": phase,
                            "elapsed_s": round(time.monotonic() - t0, 2),
                            "error": sanitize_error(exc),
                            "resolutions_seen": resolutions_seen,
                        }
                    # Transient no-signal / POST blackout is expected during reboot.
                    pass

                if time.monotonic() >= deadline:
                    return {
                        "reached": False,
                        "phase": phase,
                        "elapsed_s": round(time.monotonic() - t0, 2),
                        "resolutions_seen": resolutions_seen,
                        "stale_seconds": stale_s,
                        "lines_sample": _format_elements_compact(last_elements)[:20],
                    }

                if press_key_while_waiting and capture_ok:
                    tap_res, _ = await self._run_journaled_action_locked(
                        tool="wait_for_boot_phase:tap",
                        params={"keys": [press_key_while_waiting]},
                        action_coro=self.backend.send_keys_direct(
                            [press_key_while_waiting], hold_ms=40
                        ),
                        verify="none",
                        wait_ms=0,
                    )
                    if not tap_res.get("ok"):
                        return {
                            "reached": False,
                            "phase": phase,
                            "elapsed_s": round(time.monotonic() - t0, 2),
                            "error": tap_res.get("error", "boot tap blocked or failed"),
                            "resolutions_seen": resolutions_seen,
                        }

                await asyncio.sleep(bounded_poll_ms / 1000.0)

    async def run_steps(
        self,
        steps: list[dict[str, Any]],
        *,
        verify: VerifyMode = "diff",
        wait_ms: int = 800,
    ) -> tuple[dict[str, Any], bytes | None]:
        """Validate ALL steps upfront with Pydantic, then execute bounded macro atomically."""
        if not steps or len(steps) > 12:
            return {"ok": False, "error": "steps must contain 1 to 12 items"}, None
        try:
            validated_steps = _STEP_LIST_ADAPTER.validate_python(steps)
        except ValidationError as exc:
            return {
                "ok": False,
                "status": "rejected",
                "error": f"Invalid step specification: {exc.error_count()} error(s)",
                "details": [
                    {"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()[:5]
                ],
            }, None

        async with self._op_lock:
            t0 = time.monotonic()
            completed: list[dict[str, Any]] = []
            last_img: bytes | None = None

            for idx, step in enumerate(validated_steps):
                is_last = idx == len(validated_steps) - 1
                step_verify: VerifyMode = verify if is_last else "none"

                if isinstance(step, WaitMsStep):
                    await asyncio.sleep(step.ms / 1000.0)
                    completed.append(
                        {"step": idx, "op": step.op, "ms": step.ms, "ok": True}
                    )
                    continue

                if isinstance(step, WaitForTextStep):
                    res, img = await self._verify_text_locked(
                        step.text,
                        timeout_ms=step.timeout_ms,
                        include_crop=step.include_crop,
                        fuzzy=step.fuzzy,
                    )
                    completed.append({"step": idx, "op": step.op, **res})
                    if img is not None:
                        last_img = img
                    if not res.get("found"):
                        return {
                            "ok": False,
                            "failed_step": idx,
                            "completed": completed,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000),
                        }, last_img
                    continue

                step_wait = (
                    step.wait_ms
                    if hasattr(step, "wait_ms") and step.wait_ms > 0
                    else (wait_ms if is_last else 0)
                )

                if isinstance(step, PressKeysStep):
                    res, img = await self._run_journaled_action_locked(
                        tool="run_steps:press_keys",
                        params={"keys": step.keys, "hold_ms": step.hold_ms},
                        action_coro=self.backend.send_keys_direct(
                            step.keys, hold_ms=step.hold_ms
                        ),
                        verify=step_verify,
                        wait_ms=step_wait,
                    )
                elif isinstance(step, TypeTextStep):
                    res, img = await self._run_journaled_action_locked(
                        tool="run_steps:type_text",
                        params={
                            "length": len(step.text),
                            "press_enter": step.press_enter,
                        },
                        action_coro=self.backend.type_text_direct(
                            step.text, press_enter=step.press_enter
                        ),
                        verify=step_verify,
                        wait_ms=step_wait,
                    )
                elif isinstance(step, ClickTextStep):
                    res, img = await self._click_text_locked(
                        step.query,
                        button=step.button,
                        double=step.double,
                        fuzzy=step.fuzzy,
                        verify=step_verify,
                        wait_ms=step_wait,
                    )
                elif isinstance(step, ClickAtStep):
                    res, img = await self._run_journaled_action_locked(
                        tool="run_steps:click_at",
                        params={"x": step.x, "y": step.y},
                        action_coro=self.backend.click_direct(
                            step.x, step.y, button=step.button, double=step.double
                        ),
                        verify=step_verify,
                        wait_ms=step_wait,
                    )
                elif isinstance(step, ScrollStep):
                    res, img = await self._run_journaled_action_locked(
                        tool="run_steps:scroll",
                        params={"delta_x": step.delta_x, "delta_y": step.delta_y},
                        action_coro=self.backend.scroll_direct(
                            step.delta_y, step.delta_x, x=step.x, y=step.y
                        ),
                        verify=step_verify,
                        wait_ms=step_wait,
                    )
                elif isinstance(step, ScrollUntilTextStep):
                    res, img = await self._scroll_until_text_locked(
                        step.query,
                        direction=step.direction,
                        max_scrolls=step.max_scrolls,
                        step=step.step,
                        x=step.x,
                        y=step.y,
                        click_after=step.click_after,
                        fuzzy=step.fuzzy,
                        verify=step_verify,
                    )
                    res = {"ok": bool(res.get("found")), **res}

                completed.append({"step": idx, "op": step.op, **res})
                if img is not None:
                    last_img = img
                if not res.get("ok"):
                    return {
                        "ok": False,
                        "failed_step": idx,
                        "completed": completed,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000),
                    }, last_img

            return {
                "ok": True,
                "steps_completed": len(completed),
                "last_step": completed[-1],
                "elapsed_ms": round((time.monotonic() - t0) * 1000),
            }, last_img


def build_mcp_server(
    controller: RM10Controller,
    *,
    profile: AblationProfile = "full",
    read_only: bool = False,
) -> Any:
    """Create the MCP 2.x stdio server exposing Collider's RM10 tools."""
    mcp_mod: Any = importlib.import_module("mcp.server.mcpserver")
    image_cls: Any = mcp_mod.Image
    server_cls: Any = mcp_mod.MCPServer

    instructions_by_profile: dict[AblationProfile, str] = {
        "vision": (
            "Collider KVM GL-RM10 server (vision-only mode). Use observe() screenshots "
            "and pixel-coordinate tools. Resolve any unresolved journal entries via "
            "reconcile_action() before sending new input."
        ),
        "ocr": (
            "Collider KVM GL-RM10 server (OCR-only mode). Use observe() OCR lines and "
            "click_text/type_text/press_keys/scroll with full OCR verification."
        ),
        "hybrid": (
            "Collider KVM GL-RM10 server (hybrid OCR + diff mode). Prefer find_text, "
            "verify_text, observe(mode='ocr'), and verify='diff'; use vision/ROI crops "
            "when exact characters or non-text UI require pixels."
        ),
        "full": (
            "Collider KVM GL-RM10 server. Batch predictable sequences with run_steps() "
            "(including wait_for_text / scroll_until_text checkpoints). Every input is "
            "durably journaled; unresolved actions block new input until reconciled via "
            "reconcile_action()."
        ),
    }

    mcp: Any = server_cls(
        f"collider-kvm-rm10-{profile}",
        instructions=instructions_by_profile[profile],
    )

    default_observe: ObserveMode = "vision" if profile == "vision" else "ocr"
    default_verify: VerifyMode = (
        "vision" if profile == "vision" else ("ocr" if profile == "ocr" else "diff")
    )

    def _effective_verify(requested: VerifyMode) -> VerifyMode:
        if profile == "vision":
            return "none" if requested == "none" else "vision"
        if profile == "ocr":
            return "none" if requested == "none" else "ocr"
        return requested

    def _pack(payload: dict[str, Any], image_bytes: bytes | None) -> Any:
        text = json.dumps(payload, separators=(",", ":"))
        if image_bytes is None:
            return text
        return [image_cls(data=image_bytes, format="jpeg"), text]

    async def observe(
        mode: ObserveMode = default_observe,
        region: list[int] | None = None,
        max_width: int = 1280,
    ) -> Any:
        """Observe remote screen. Returns OCR lines and/or resized JPEG image."""
        eff_mode: ObserveMode = (
            "vision" if profile == "vision" else ("ocr" if profile == "ocr" else mode)
        )
        reg: tuple[int, int, int, int] | None = None
        if region is not None:
            if (
                len(region) != 4
                or any(int(v) < 0 for v in region[:2])
                or int(region[2]) <= 0
                or int(region[3]) <= 0
            ):
                return _pack(
                    {
                        "ok": False,
                        "error": "region must be [x, y, width, height] with non-negative x, y and positive width, height",
                    },
                    None,
                )
            reg = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
        payload, img = await controller.observe(
            mode=eff_mode, region=reg, max_width=max_width
        )
        return _pack(payload, img)

    async def find_text(
        query: str, crop_if_low_conf: bool = True, fuzzy: bool = True
    ) -> Any:
        """Fast OCR lookup returning (cx, cy) of matching text with auto-ROI crop if conf < 0.85."""
        payload, img = await controller.find_text(
            query, crop_if_low_conf=crop_if_low_conf, fuzzy=fuzzy
        )
        return _pack(payload, img)

    async def verify_text(
        expected: str,
        timeout_ms: int = 2000,
        include_crop: bool = False,
        fuzzy: bool = False,
    ) -> Any:
        """Deterministically poll until expected text appears on screen (strict by default)."""
        payload, img = await controller.verify_text(
            expected,
            timeout_ms=timeout_ms,
            include_crop=include_crop,
            fuzzy=fuzzy,
        )
        return _pack(payload, img)

    async def run_steps(
        steps: list[dict[str, Any]],
        verify: VerifyMode = "diff",
        wait_ms: int = 800,
    ) -> Any:
        """Execute up to 12 upfront-validated steps in one round-trip, failing fast and
        journaling each HID step."""
        payload, img = await controller.run_steps(steps, verify=verify, wait_ms=wait_ms)
        return _pack(payload, img)

    async def click_text(
        query: str,
        button: Literal["left", "right", "middle"] = "left",
        double: bool = False,
        occurrence: int = 0,
        fuzzy: bool = False,
        verify: VerifyMode = default_verify,
        wait_ms: int = 800,
    ) -> Any:
        """Find visible text via strict local OCR (set fuzzy=True for stylized BIOS fonts),
        click its center, and return post-action verification."""
        payload, img = await controller.click_text(
            query,
            button=button,
            double=double,
            occurrence=occurrence,
            fuzzy=fuzzy,
            verify=_effective_verify(verify),
            wait_ms=wait_ms,
        )
        return _pack(payload, img)

    async def click_at(
        x: int,
        y: int,
        button: Literal["left", "right", "middle"] = "left",
        double: bool = False,
        verify: VerifyMode = default_verify,
        wait_ms: int = 800,
    ) -> Any:
        """Click exact NATIVE screen pixel coordinates (x, y). If reading coordinates from a
        downscaled vision image, multiply by `scale_to_native` from observe()."""
        payload, img = await controller.run_journaled_action(
            tool="click_at",
            params={"x": x, "y": y, "button": button, "double": double},
            action_coro=controller.backend.click_direct(
                x, y, button=button, double=double
            ),
            verify=_effective_verify(verify),
            wait_ms=wait_ms,
        )
        return _pack(payload, img)

    async def type_text(
        text: str,
        press_enter: bool = False,
        verify: VerifyMode = default_verify,
        wait_ms: int = 800,
    ) -> Any:
        """Type US-layout text (optionally followed by Enter) and return post-action verification."""
        payload, img = await controller.run_journaled_action(
            tool="type_text",
            params={"length": len(text), "press_enter": press_enter},
            action_coro=controller.backend.type_text_direct(
                text, press_enter=press_enter
            ),
            verify=_effective_verify(verify),
            wait_ms=wait_ms,
        )
        return _pack(payload, img)

    async def press_keys(
        keys: list[str],
        hold_ms: int = 50,
        verify: VerifyMode = default_verify,
        wait_ms: int = 900,
    ) -> Any:
        """Press a single key or modifier chord with policy enforcement & release cleanup."""
        payload, img = await controller.run_journaled_action(
            tool="press_keys",
            params={"keys": keys, "hold_ms": hold_ms},
            action_coro=controller.backend.send_keys_direct(keys, hold_ms=hold_ms),
            verify=_effective_verify(verify),
            wait_ms=wait_ms,
        )
        return _pack(payload, img)

    async def scroll(
        delta_y: int,
        delta_x: int = 0,
        x: int | None = None,
        y: int | None = None,
        verify: VerifyMode = default_verify,
        wait_ms: int = 800,
    ) -> Any:
        """Scroll mouse wheel in wheel notches (positive delta_y scrolls DOWN, negative scrolls UP;
        typically 3 to 15 notches, automatically clamped to [-40, 40])."""
        eff_y = max(-40, min(40, int(delta_y)))
        eff_x = max(-40, min(40, int(delta_x)))
        payload, img = await controller.run_journaled_action(
            tool="scroll",
            params={"delta_x": eff_x, "delta_y": eff_y, "x": x, "y": y},
            action_coro=controller.backend.scroll_direct(eff_y, eff_x, x=x, y=y),
            verify=_effective_verify(verify),
            wait_ms=wait_ms,
        )
        if eff_y != delta_y or eff_x != delta_x:
            payload["clamped_from"] = {"delta_x": delta_x, "delta_y": delta_y}
        return _pack(payload, img)

    async def scroll_until_text(
        query: str,
        direction: Literal["down", "up"] = "down",
        max_scrolls: int = 8,
        step: int = 12,
        x: int | None = None,
        y: int | None = None,
        click_after: bool = False,
        fuzzy: bool = False,
        verify: VerifyMode = default_verify,
    ) -> Any:
        """Scroll locally until `query` appears via OCR; optionally click it in one call."""
        payload, img = await controller.scroll_until_text(
            query,
            direction=direction,
            max_scrolls=max_scrolls,
            step=step,
            x=x,
            y=y,
            click_after=click_after,
            fuzzy=fuzzy,
            verify=_effective_verify(verify),
        )
        return _pack(payload, img)

    async def wait_for_boot_phase(
        phase: BootPhase,
        text: str = "",
        timeout_s: int = 60,
        poll_ms: int = 500,
        press_key_while_waiting: str | None = None,
    ) -> str:
        """Wait across resolution switches and stale-frame boot windows for a boot phase."""
        payload = await controller.wait_for_boot_phase(
            phase,
            text=text,
            timeout_s=timeout_s,
            poll_ms=poll_ms,
            press_key_while_waiting=press_key_while_waiting,
        )
        return json.dumps(payload, separators=(",", ":"))

    async def release_all() -> str:
        """Release all tracked keys and standard modifier keys (allowed during recovery)."""
        payload, _ = await controller.run_journaled_action(
            tool="release_all",
            params={},
            action_coro=controller.backend.release_all_direct(),
            verify="none",
            wait_ms=0,
            allow_when_unresolved=True,
        )
        return json.dumps(payload, separators=(",", ":"))

    async def journal_status(limit: int = 10) -> str:
        """Inspect recent durably journaled RM10 actions and unresolved intents for this target."""
        status = await controller.backend.status()
        return json.dumps(
            {
                "target_id": status.target_id,
                "uncertain_or_inflight": controller.journal.uncertain_or_inflight(
                    target_id=status.target_id
                ),
                "recent": controller.journal.recent(
                    limit=limit, target_id=status.target_id
                ),
            },
            separators=(",", ":"),
        )

    async def reconcile_action(
        action_id: str,
        disposition: ReconcileDisposition,
        note: str = "",
    ) -> str:
        """Resolve an unresolved in_flight or uncertain journal entry after observing the screen."""
        payload = await controller.reconcile_action(action_id, disposition, note=note)
        return json.dumps(payload, separators=(",", ":"))

    tools_by_profile: dict[AblationProfile, tuple[Any, ...]] = {
        "vision": (
            observe,
            click_at,
            type_text,
            press_keys,
            scroll,
            release_all,
            journal_status,
            reconcile_action,
        ),
        "ocr": (
            observe,
            click_text,
            click_at,
            type_text,
            press_keys,
            scroll,
            release_all,
            journal_status,
            reconcile_action,
        ),
        "hybrid": (
            observe,
            find_text,
            verify_text,
            scroll_until_text,
            wait_for_boot_phase,
            click_text,
            click_at,
            type_text,
            press_keys,
            scroll,
            release_all,
            journal_status,
            reconcile_action,
        ),
        "full": (
            observe,
            find_text,
            verify_text,
            scroll_until_text,
            wait_for_boot_phase,
            run_steps,
            click_text,
            click_at,
            type_text,
            press_keys,
            scroll,
            release_all,
            journal_status,
            reconcile_action,
        ),
    }

    read_only_tools: tuple[Any, ...] = (
        (observe, journal_status)
        if profile in ("vision", "ocr")
        else (observe, find_text, verify_text, journal_status)
    )
    selected_tools = read_only_tools if read_only else tools_by_profile[profile]
    for fn in selected_tools:
        mcp.add_tool(fn)

    return mcp


def _default_journal_path() -> Path:
    return Path.home() / ".local" / "state" / "collider-kvm" / "rm10-journal.sqlite"


def parse_blocked_keys_from_env(
    env: dict[str, str] | os._Environ[str],
) -> tuple[str, ...]:
    """Parse blocked keys from COLLIDER_RM10_BLOCKED_KEYS and COLLIDER_RM10_SAFE_BIOS."""
    keys: list[str] = []
    raw_blocked = env.get("COLLIDER_RM10_BLOCKED_KEYS", "").strip()
    if raw_blocked:
        for item in raw_blocked.split(","):
            tok = item.strip()
            if tok and tok not in keys:
                keys.append(tok)
    if env.get("COLLIDER_RM10_SAFE_BIOS", "").strip().lower() in ("1", "true", "yes"):
        if "F10" not in keys:
            keys.append("F10")
    return tuple(keys)


def main() -> None:
    host = os.environ.get("COLLIDER_RM10_HOST", "").strip()
    password = os.environ.get("COLLIDER_RM10_PASSWORD", "").strip()
    if not host or not password:
        raise SystemExit("COLLIDER_RM10_HOST and COLLIDER_RM10_PASSWORD must be set.")
    user = os.environ.get("COLLIDER_RM10_USER", "admin").strip() or "admin"
    ca_env = os.environ.get("COLLIDER_RM10_CA_FILE", "").strip()
    journal_env = os.environ.get("COLLIDER_RM10_JOURNAL", "").strip()
    journal_path = Path(journal_env) if journal_env else _default_journal_path()

    raw_profile = os.environ.get("COLLIDER_RM10_PROFILE", "full").strip().lower()
    profile: AblationProfile = (
        raw_profile  # type: ignore[assignment]
        if raw_profile in ("full", "hybrid", "ocr", "vision")
        else "full"
    )
    blocked_keys = parse_blocked_keys_from_env(os.environ)
    auto_pillarbox = os.environ.get(
        "COLLIDER_RM10_AUTO_PILLARBOX", ""
    ).strip().lower() in ("1", "true", "yes")
    read_only = os.environ.get("COLLIDER_RM10_READ_ONLY", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    config = RM10Config(
        host=host,
        username=user,
        password=password,
        ca_file=Path(ca_env) if ca_env else None,
        verify_tls=True,
        target_id=f"rm10-{host}",
        auto_pillarbox=auto_pillarbox,
        blocked_keys=blocked_keys,
    )
    backend = RM10Backend(config)
    journal = RM10ActionJournal(journal_path)
    controller = RM10Controller(backend=backend, journal=journal)
    server = build_mcp_server(controller, profile=profile, read_only=read_only)
    try:
        server.run(transport="stdio")
    finally:
        journal.close()


if __name__ == "__main__":
    main()
