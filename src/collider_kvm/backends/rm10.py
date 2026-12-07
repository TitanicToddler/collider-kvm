"""GL.iNet GL-RM10 (GLKVM kvmd) backend implementing Collider's Backend contract.

Key guarantees:
- Verified HTTPS TLS (custom CA bundle supported; never silently disables TLS).
- Header-based session authentication (never leaks tokens in URLs, logs, or errors).
- Serialized per-target validation + observation consumption before any I/O.
- Pre-I/O contract violations return rejected/not_applied without touching the wire.
- Post-dispatch transport/timeout failures return uncertain/unknown (never replayed).
- Pre-dispatch key tracking and BaseException-safe release cleanup on chords & typing.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import ssl
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from collider_kvm.contracts.actions import (
    Acknowledgement,
    Action,
    ActionError,
    KeyPress,
    PointerClick,
    PointerMove,
    ReleaseAll,
    Scroll,
)
from collider_kvm.contracts.backend import (
    BackendStatus,
    Capabilities,
    ContractViolation,
    validate_action,
)
from collider_kvm.contracts.observations import (
    CaptureMetadata,
    CoordinateTransform,
    Dimensions,
    Observation,
    Point,
)

# Suppress httpx/httpcore INFO URL logging so HID key parameters and paths never
# leak into stderr/MCP logs during normal operation.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def sanitize_error(exc: BaseException) -> str:
    """Return a safe, non-empty error summary with zero query parameters or tokens."""
    if isinstance(exc, httpx.HTTPStatusError):
        return (
            f"HTTPStatusError: HTTP {exc.response.status_code} "
            f"on {exc.request.url.path}"
        )
    if isinstance(exc, httpx.RequestError):
        return f"{type(exc).__name__} on {exc.request.url.path}"
    msg = str(exc).strip()
    if "auth_token=" in msg:
        msg = msg.split("auth_token=", 1)[0] + "auth_token=[REDACTED]"
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


US_KEY_CODES: tuple[str, ...] = (
    *(f"Key{chr(c)}" for c in range(ord("A"), ord("Z") + 1)),
    *(f"Digit{d}" for d in range(10)),
    *(f"F{n}" for n in range(1, 13)),
    "Enter",
    "Escape",
    "Backspace",
    "Tab",
    "Space",
    "Minus",
    "Equal",
    "BracketLeft",
    "BracketRight",
    "Backslash",
    "Semicolon",
    "Quote",
    "Backquote",
    "Comma",
    "Period",
    "Slash",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
    "PageUp",
    "PageDown",
    "Insert",
    "Delete",
    "CapsLock",
    "PrintScreen",
)

US_MODIFIER_CODES: tuple[str, ...] = (
    "ControlLeft",
    "ControlRight",
    "ShiftLeft",
    "ShiftRight",
    "AltLeft",
    "AltRight",
    "MetaLeft",
    "MetaRight",
)

_CHAR_TO_KEY: dict[str, tuple[str, bool]] = {
    **{chr(c): (f"Key{chr(c).upper()}", False) for c in range(ord("a"), ord("z") + 1)},
    **{chr(c): (f"Key{chr(c)}", True) for c in range(ord("A"), ord("Z") + 1)},
    "0": ("Digit0", False),
    "1": ("Digit1", False),
    "2": ("Digit2", False),
    "3": ("Digit3", False),
    "4": ("Digit4", False),
    "5": ("Digit5", False),
    "6": ("Digit6", False),
    "7": ("Digit7", False),
    "8": ("Digit8", False),
    "9": ("Digit9", False),
    ")": ("Digit0", True),
    "!": ("Digit1", True),
    "@": ("Digit2", True),
    "#": ("Digit3", True),
    "$": ("Digit4", True),
    "%": ("Digit5", True),
    "^": ("Digit6", True),
    "&": ("Digit7", True),
    "*": ("Digit8", True),
    "(": ("Digit9", True),
    " ": ("Space", False),
    "\t": ("Tab", False),
    "\n": ("Enter", False),
    "-": ("Minus", False),
    "_": ("Minus", True),
    "=": ("Equal", False),
    "+": ("Equal", True),
    "[": ("BracketLeft", False),
    "{": ("BracketLeft", True),
    "]": ("BracketRight", False),
    "}": ("BracketRight", True),
    "\\": ("Backslash", False),
    "|": ("Backslash", True),
    ";": ("Semicolon", False),
    ":": ("Semicolon", True),
    "'": ("Quote", False),
    '"': ("Quote", True),
    "`": ("Backquote", False),
    "~": ("Backquote", True),
    ",": ("Comma", False),
    "<": ("Comma", True),
    ".": ("Period", False),
    ">": ("Period", True),
    "/": ("Slash", False),
    "?": ("Slash", True),
}

_KEY_ALIASES: dict[str, str] = {
    "ctrl": "ControlLeft",
    "control": "ControlLeft",
    "shift": "ShiftLeft",
    "alt": "AltLeft",
    "meta": "MetaLeft",
    "win": "MetaLeft",
    "super": "MetaLeft",
    "cmd": "MetaLeft",
    "enter": "Enter",
    "return": "Enter",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "Space",
    "backspace": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
}


def normalize_key_code(name: str) -> str:
    """Normalize friendly key names (e.g. 'Win', 'r', 'Enter') to KeyboardEvent.code."""
    stripped = name.strip()
    if stripped in US_KEY_CODES or stripped in US_MODIFIER_CODES:
        return stripped
    lower = stripped.lower()
    if lower in _KEY_ALIASES:
        return _KEY_ALIASES[lower]
    if len(stripped) == 1 and stripped.isalpha():
        return f"Key{stripped.upper()}"
    if len(stripped) == 1 and stripped.isdigit():
        return f"Digit{stripped}"
    if lower.startswith("f") and lower[1:].isdigit():
        num = int(lower[1:])
        if 1 <= num <= 12:
            return f"F{num}"
    return stripped


_STANDARD_ASPECT_RATIOS: tuple[float, ...] = (
    16 / 9,
    16 / 10,
    3 / 2,
    4 / 3,
    5 / 4,
)


def _matches_standard_aspect(width: int, height: int, tol: float = 0.015) -> bool:
    if width <= 0 or height <= 0:
        return False
    ratio = width / height
    return any(abs(ratio - std) <= tol for std in _STANDARD_ASPECT_RATIOS)


def detect_active_rect(
    jpeg_bytes: bytes,
    *,
    black_threshold: int = 22,
    min_bar_ratio: float = 0.02,
    max_bar_ratio: float = 0.25,
) -> tuple[int, int, int, int]:
    """Opt-in symmetric pillarbox/letterbox detector with strict aspect matching.

    Only returns a cropped active rect when bars are strictly symmetric, single-axis
    (pillarbox OR letterbox, never a centered floating window), and match a standard
    display aspect ratio within +/-0.015.
    """
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        orig_w, orig_h = img.size
        thumb_w = min(320, orig_w)
        thumb_h = max(1, round(orig_h * (thumb_w / orig_w)))
        gray = img.convert("L").resize((thumb_w, thumb_h), Image.Resampling.BILINEAR)
        mask = gray.point(lambda p: 255 if p > black_threshold else 0)
        bbox = mask.getbbox()
        if bbox is None:
            return (0, 0, orig_w, orig_h)
        bx0, by0, bx1, by1 = bbox
        left_ratio = bx0 / thumb_w
        right_ratio = (thumb_w - bx1) / thumb_w
        top_ratio = by0 / thumb_h
        bottom_ratio = (thumb_h - by1) / thumb_h

        has_pillar = (
            min_bar_ratio <= left_ratio <= max_bar_ratio
            and min_bar_ratio <= right_ratio <= max_bar_ratio
            and abs(left_ratio - right_ratio) <= 0.02
            and top_ratio < 0.01
            and bottom_ratio < 0.01
        )
        has_letter = (
            min_bar_ratio <= top_ratio <= max_bar_ratio
            and min_bar_ratio <= bottom_ratio <= max_bar_ratio
            and abs(top_ratio - bottom_ratio) <= 0.02
            and left_ratio < 0.01
            and right_ratio < 0.01
        )
        if has_pillar:
            left_px = round(bx0 * (orig_w / thumb_w))
            right_px = round(bx1 * (orig_w / thumb_w))
            active_w = max(1, right_px - left_px)
            if _matches_standard_aspect(active_w, orig_h):
                return (left_px, 0, active_w, orig_h)
        if has_letter:
            top_px = round(by0 * (orig_h / thumb_h))
            bottom_px = round(by1 * (orig_h / thumb_h))
            active_h = max(1, bottom_px - top_px)
            if _matches_standard_aspect(orig_w, active_h):
                return (0, top_px, orig_w, active_h)
        return (0, 0, orig_w, orig_h)


class PreDispatchError(ValueError):
    """Raised ONLY before any HID I/O is dispatched (validation or policy rejection)."""


class PolicyError(PreDispatchError):
    """Raised before dispatch when a key or action violates RM10 safety policy."""


def pixel_to_hid_abs(
    x: int,
    y: int,
    width: int,
    height: int,
    *,
    active_rect: tuple[int, int, int, int] | None = None,
) -> tuple[int, int]:
    """Map zero-based native pixel center to signed 16-bit USB HID digitizer coords."""
    if width <= 0 or height <= 0:
        raise PreDispatchError("display dimensions must be positive")
    if not (0 <= x < width and 0 <= y < height):
        raise PreDispatchError(f"pixel ({x}, {y}) outside {width}x{height}")
    left, top, active_w, active_h = active_rect or (0, 0, width, height)
    if not (left <= x < left + active_w and top <= y < top + active_h):
        raise PreDispatchError(
            f"pixel ({x}, {y}) outside active display rect {(left, top, active_w, active_h)}"
        )
    norm_x = (x - left + 0.5) / active_w
    norm_y = (y - top + 0.5) / active_h
    hid_x = round(norm_x * 65535.0) - 32768
    hid_y = round(norm_y * 65535.0) - 32768
    return max(-32768, min(32767, hid_x)), max(-32768, min(32767, hid_y))


@dataclass(frozen=True)
class RM10Config:
    host: str
    username: str = "admin"
    password: str = ""
    scheme: str = "https"
    port: int = 443
    ca_file: Path | None = None
    verify_tls: bool = True
    target_id: str = "gl-rm10"
    request_timeout_seconds: float = 15.0
    snapshot_timeout_seconds: float = 3.5
    preview_max_width: int | None = None
    auto_pillarbox: bool = False
    token_in_query: bool = False
    blocked_keys: tuple[str, ...] = ()

    @property
    def base_url(self) -> str:
        default_port = 443 if self.scheme == "https" else 80
        host_part = (
            self.host if self.port == default_port else f"{self.host}:{self.port}"
        )
        return f"{self.scheme}://{host_part}"


@dataclass(frozen=True)
class RawFrame:
    jpeg_bytes: bytes
    width: int
    height: int
    sha256: str
    received_at: datetime
    active_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)


class RM10Backend:
    """Async GL-RM10 adapter satisfying Collider KVM's Backend protocol."""

    def __init__(
        self,
        config: RM10Config,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._connection_generation: int = 1
        self._connected: bool = False
        self._geometry = CoordinateTransform(
            native=Dimensions(width=1920, height=1080),
            preview=Dimensions(width=1920, height=1080),
        )
        self._active_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._pending_active_rect: tuple[int, int, int, int] | None = None
        self._latest_observation: Observation | None = None
        self._held_keys: list[str] = []
        self._blocked_keys: frozenset[str] = frozenset(
            normalize_key_code(k) for k in config.blocked_keys
        )
        self._capabilities = Capabilities(
            key_codes=US_KEY_CODES,
            modifier_codes=US_MODIFIER_CODES,
            max_key_hold_seconds=10.0,
            pointer_move=True,
            pointer_click=True,
            scroll=True,
            release_all=True,
            media_mount=False,
            media_eject=False,
            power_operations=(),
        )

        verify: bool | ssl.SSLContext = config.verify_tls
        if config.ca_file is not None:
            ctx = ssl.create_default_context(cafile=str(config.ca_file))
            verify = ctx

        self._client = httpx.AsyncClient(
            base_url=config.base_url,
            verify=verify,
            timeout=httpx.Timeout(config.request_timeout_seconds),
            follow_redirects=False,
            transport=transport,
        )

    @property
    def active_rect(self) -> tuple[int, int, int, int]:
        return self._active_rect

    @property
    def held_keys(self) -> tuple[str, ...]:
        return tuple(self._held_keys)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _auth_params(self) -> dict[str, str]:
        if not self._token or not self._config.token_in_query:
            return {}
        return {"auth_token": self._token}

    def _auth_headers(self) -> dict[str, str]:
        if not self._token:
            return {}
        return {"token": self._token}

    def _check_key_policy(self, codes: list[str]) -> None:
        blocked = [c for c in codes if c in self._blocked_keys]
        if blocked:
            raise PolicyError(f"Blocked key(s) by RM10 policy: {', '.join(blocked)}")

    async def _login_locked(self) -> None:
        try:
            resp = await self._client.post(
                "/api/auth/login",
                data={"user": self._config.username, "passwd": self._config.password},
            )
            resp.raise_for_status()
        except Exception as exc:
            raise RuntimeError(f"RM10 login failed: {sanitize_error(exc)}") from exc
        payload: dict[str, Any] = resp.json()
        if not payload.get("ok"):
            raise RuntimeError("RM10 login rejected by device")
        token = str((payload.get("result") or {}).get("token") or "")
        if not token:
            raise RuntimeError("RM10 login succeeded without session token")
        if self._token is not None:
            self._connection_generation += 1
            self._latest_observation = None
        self._token = token
        self._connected = True

    async def _ensure_session_locked(self) -> None:
        if not self._token:
            await self._login_locked()

    async def _request_locked(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        allow_relogin: bool = True,
        timeout: float | None = None,
    ) -> httpx.Response:
        await self._ensure_session_locked()
        merged_params = {**self._auth_params(), **(params or {})}
        merged_headers = {**self._auth_headers(), **(headers or {})}
        req_timeout = (
            httpx.Timeout(timeout)
            if timeout is not None
            else httpx.Timeout(self._config.request_timeout_seconds)
        )
        resp = await self._client.request(
            method,
            path,
            params=merged_params,
            content=content,
            headers=merged_headers,
            timeout=req_timeout,
        )
        if resp.status_code in (401, 403) and allow_relogin:
            await self._login_locked()
            merged_params = {**self._auth_params(), **(params or {})}
            merged_headers = {**self._auth_headers(), **(headers or {})}
            resp = await self._client.request(
                method,
                path,
                params=merged_params,
                content=content,
                headers=merged_headers,
                timeout=req_timeout,
            )
        resp.raise_for_status()
        return resp

    async def _request_hid_locked(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Dispatch one HID request, allowing relogin on pre-execution 401/403 only."""
        resp = await self._request_locked(
            "POST",
            path,
            params=params,
            content=content,
            headers=headers,
            allow_relogin=True,
        )
        # Validate JSON ok envelope when kvmd returns JSON.
        # Malformed JSON AFTER HID POST must raise RuntimeError (never ValueError/PreDispatchError).
        ctype = resp.headers.get("content-type", "")
        if "json" in ctype.lower():
            try:
                body = resp.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"RM10 HID returned malformed JSON on {path}"
                ) from exc
            if not isinstance(body, dict) or body.get("ok") is not True:
                raise RuntimeError(f"RM10 HID rejected on {path}")

    async def capture_frame(self) -> RawFrame:
        """Read-only fresh JPEG frame capture (never mutates display/EDID state)."""
        async with self._lock:
            return await self._capture_frame_locked()

    async def _capture_frame_locked(self) -> RawFrame:
        try:
            resp = await self._request_locked(
                "GET",
                "/streamer/snapshot",
                timeout=self._config.snapshot_timeout_seconds,
            )
            raw = resp.content
            if not raw:
                raise RuntimeError("RM10 returned empty snapshot payload")
        except Exception as exc:
            raise RuntimeError(
                f"RM10 snapshot unavailable ({sanitize_error(exc)})"
            ) from exc

        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            if img.format != "JPEG":
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=85)
                raw = buf.getvalue()

        new_geometry = self._compute_geometry(width, height)
        if new_geometry != self._geometry:
            self._geometry = new_geometry
            self._latest_observation = None
            self._active_rect = (0, 0, width, height)
            self._pending_active_rect = None

        if self._config.auto_pillarbox:
            candidate_rect = detect_active_rect(raw)
            if candidate_rect == (0, 0, width, height):
                self._active_rect = candidate_rect
                self._pending_active_rect = None
            elif self._pending_active_rect is not None and all(
                abs(a - b) <= 8
                for a, b in zip(candidate_rect, self._pending_active_rect, strict=True)
            ):
                self._active_rect = candidate_rect
            else:
                self._pending_active_rect = candidate_rect
        else:
            self._active_rect = (0, 0, width, height)

        return RawFrame(
            jpeg_bytes=raw,
            width=width,
            height=height,
            sha256=hashlib.sha256(raw).hexdigest(),
            received_at=datetime.now(UTC),
            active_rect=self._active_rect,
        )

    def _compute_geometry(self, native_w: int, native_h: int) -> CoordinateTransform:
        preview_w, preview_h = native_w, native_h
        max_w = self._config.preview_max_width
        if max_w is not None and native_w > max_w:
            preview_w = max_w
            preview_h = max(1, round(native_h * (max_w / native_w)))
        return CoordinateTransform(
            native=Dimensions(width=native_w, height=native_h),
            preview=Dimensions(width=preview_w, height=preview_h),
        )

    async def status(self) -> BackendStatus:
        async with self._lock:
            return BackendStatus(
                target_id=self._config.target_id,
                connection_generation=self._connection_generation,
                connected=self._connected,
                geometry=self._geometry,
                capabilities=self._capabilities,
            )

    async def observe(self) -> Observation:
        """Capture a fresh observation obeying Collider's strict Backend contract."""
        async with self._lock:
            frame = await self._capture_frame_locked()
            with Image.open(io.BytesIO(frame.jpeg_bytes)) as img:
                preview = self._geometry.preview
                out_img: Image.Image = img
                if (img.width, img.height) != (preview.width, preview.height):
                    out_img = img.resize(
                        (preview.width, preview.height), Image.Resampling.LANCZOS
                    )
                png_buf = io.BytesIO()
                out_img.save(png_buf, format="PNG")
                png_bytes = png_buf.getvalue()

            obs_id = f"obs-{uuid.uuid4().hex[:12]}"
            observation = Observation(
                observation_id=obs_id,
                target_id=self._config.target_id,
                connection_generation=self._connection_generation,
                received_at=frame.received_at,
                capture=CaptureMetadata(
                    provenance="device",
                    source_frame_id=frame.sha256[:16],
                    liveness="unknown",
                ),
                geometry=self._geometry,
                image_ref=f"rm10://{self._config.target_id}/{frame.sha256[:16]}.png",
                image_png=png_bytes,
            )
            self._latest_observation = observation
            return observation

    async def send(self, action: Action) -> Acknowledgement:
        """Validate, consume observation, and dispatch one HID operation without replay."""
        try:
            validated = Action.model_validate(action.model_dump())
        except Exception as exc:
            return Acknowledgement(
                run_id=action.run_id,
                action_id=action.action_id,
                target_id=action.target_id,
                connection_generation=action.connection_generation,
                acknowledged_at=datetime.now(UTC),
                status="rejected",
                application="not_applied",
                error=ActionError(code="invalid_action", message=sanitize_error(exc)),
            )

        async with self._lock:
            current_status = BackendStatus(
                target_id=self._config.target_id,
                connection_generation=self._connection_generation,
                connected=self._connected,
                geometry=self._geometry,
                capabilities=self._capabilities,
            )
            try:
                native_point = validate_action(
                    validated,
                    observation=self._latest_observation,
                    status=current_status,
                )
            except ContractViolation as violation:
                return Acknowledgement(
                    run_id=validated.run_id,
                    action_id=validated.action_id,
                    target_id=validated.target_id,
                    connection_generation=validated.connection_generation,
                    acknowledged_at=datetime.now(UTC),
                    status="rejected",
                    application="not_applied",
                    error=violation.error,
                )

            # Pre-I/O policy & geometry checks MUST run before consuming observation.
            op = validated.operation
            try:
                if isinstance(op, KeyPress):
                    self._check_key_policy([*op.modifiers, op.key])
                elif isinstance(op, (PointerMove, PointerClick)):
                    if native_point is None:
                        raise PreDispatchError("missing validated native point")
                    pixel_to_hid_abs(
                        native_point.x,
                        native_point.y,
                        self._geometry.native.width,
                        self._geometry.native.height,
                        active_rect=self._active_rect,
                    )
            except PreDispatchError as exc:
                return Acknowledgement(
                    run_id=validated.run_id,
                    action_id=validated.action_id,
                    target_id=validated.target_id,
                    connection_generation=validated.connection_generation,
                    acknowledged_at=datetime.now(UTC),
                    status="rejected",
                    application="not_applied",
                    error=ActionError(
                        code="invalid_action", message=sanitize_error(exc)
                    ),
                )

            # Consume observation BEFORE entering target I/O (contract invariant).
            self._latest_observation = None
            return await self._dispatch_locked(validated, native_point)

    async def _dispatch_locked(
        self, action: Action, native_point: Point | None
    ) -> Acknowledgement:
        op = action.operation
        try:
            async with asyncio.timeout(action.timeout_seconds):
                if isinstance(op, KeyPress):
                    self._check_key_policy([*op.modifiers, op.key])
                    await self._send_key_press_locked(
                        op.key, op.modifiers, op.hold_seconds
                    )
                elif isinstance(op, PointerMove):
                    if native_point is None:
                        raise RuntimeError("missing validated native point")
                    await self._send_mouse_move_locked(native_point.x, native_point.y)
                elif isinstance(op, PointerClick):
                    if native_point is None:
                        raise RuntimeError("missing validated native point")
                    await self._send_mouse_move_locked(native_point.x, native_point.y)
                    await self._send_mouse_button_locked(op.button)
                elif isinstance(op, Scroll):
                    await self._send_scroll_locked(op.delta_x, op.delta_y)
                elif isinstance(op, ReleaseAll):
                    await self._release_all_locked()
                else:
                    return Acknowledgement(
                        run_id=action.run_id,
                        action_id=action.action_id,
                        target_id=action.target_id,
                        connection_generation=action.connection_generation,
                        acknowledged_at=datetime.now(UTC),
                        status="rejected",
                        application="not_applied",
                        error=ActionError(
                            code="unsupported_operation",
                            message=f"operation {op.kind!r} unsupported on RM10",
                        ),
                    )
        except PreDispatchError as exc:
            return Acknowledgement(
                run_id=action.run_id,
                action_id=action.action_id,
                target_id=action.target_id,
                connection_generation=action.connection_generation,
                acknowledged_at=datetime.now(UTC),
                status="rejected",
                application="not_applied",
                error=ActionError(code="invalid_action", message=sanitize_error(exc)),
            )
        except TimeoutError:
            return Acknowledgement(
                run_id=action.run_id,
                action_id=action.action_id,
                target_id=action.target_id,
                connection_generation=action.connection_generation,
                acknowledged_at=datetime.now(UTC),
                status="uncertain",
                application="unknown",
                error=ActionError(
                    code="timeout",
                    message="RM10 HID dispatch timed out; outcome unknown",
                ),
            )
        except Exception as exc:
            return Acknowledgement(
                run_id=action.run_id,
                action_id=action.action_id,
                target_id=action.target_id,
                connection_generation=action.connection_generation,
                acknowledged_at=datetime.now(UTC),
                status="uncertain",
                application="unknown",
                error=ActionError(
                    code="transport_error",
                    message=f"RM10 HID transport error: {sanitize_error(exc)}",
                ),
            )

        return Acknowledgement(
            run_id=action.run_id,
            action_id=action.action_id,
            target_id=action.target_id,
            connection_generation=action.connection_generation,
            acknowledged_at=datetime.now(UTC),
            status="accepted",
            application="unknown",
        )

    # ---- Direct HID primitives with pre-dispatch key tracking & safe release ----

    async def _send_key_event_locked(self, key: str, state: int) -> None:
        await self._request_hid_locked(
            "/api/hid/events/send_key",
            params={"key": key, "state": str(state)},
        )

    async def _release_keys_best_effort(self, codes: list[str]) -> list[str]:
        """Attempt to release each key, catching BaseException; return any unreleased keys."""
        failed: list[str] = []
        for code in reversed(codes):
            try:
                await asyncio.shield(self._send_key_event_locked(code, 0))
                if code in self._held_keys:
                    self._held_keys.remove(code)
            except BaseException:
                failed.append(code)
        return failed

    async def _send_key_press_locked(
        self, key: str, modifiers: tuple[str, ...], hold_seconds: float
    ) -> None:
        # Track keys BEFORE dispatching key-down so lost responses remain tracked.
        attempted: list[str] = []
        primary_exc: BaseException | None = None
        try:
            for mod in modifiers:
                attempted.append(mod)
                self._held_keys.append(mod)
                await self._send_key_event_locked(mod, 1)
            attempted.append(key)
            self._held_keys.append(key)
            await self._send_key_event_locked(key, 1)
            if hold_seconds > 0:
                await asyncio.sleep(hold_seconds)
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            failed = await self._release_keys_best_effort(attempted)
            if failed and primary_exc is None:
                raise RuntimeError(
                    f"Failed to release key(s): {', '.join(failed)}; state uncertain"
                )

    async def _send_mouse_move_locked(
        self,
        x: int,
        y: int,
        *,
        geometry: tuple[int, int] | None = None,
        active_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        width, height = geometry or (
            self._geometry.native.width,
            self._geometry.native.height,
        )
        rect = active_rect or self._active_rect
        hid_x, hid_y = pixel_to_hid_abs(x, y, width, height, active_rect=rect)
        await self._request_hid_locked(
            "/api/hid/events/send_mouse_move",
            params={"to_x": str(hid_x), "to_y": str(hid_y)},
        )

    async def _send_mouse_button_locked(
        self, button: str, *, double: bool = False
    ) -> None:
        clicks = 2 if double else 1
        for idx in range(clicks):
            await self._request_hid_locked(
                "/api/hid/events/send_mouse_button",
                params={"button": button},
            )
            if idx == 0 and double:
                await asyncio.sleep(0.06)

    async def _send_scroll_locked(self, delta_x: int, delta_y: int) -> None:
        if not (-100 <= delta_x <= 100 and -100 <= delta_y <= 100):
            raise PreDispatchError("scroll deltas must be in [-100, 100]")
        rem_x = delta_x
        rem_y = -delta_y
        step = 3
        first = True
        while rem_x != 0 or rem_y != 0:
            chunk_x = max(-step, min(step, rem_x))
            chunk_y = max(-step, min(step, rem_y))
            rem_x -= chunk_x
            rem_y -= chunk_y
            if not first:
                await asyncio.sleep(0.025)
            first = False
            await self._request_hid_locked(
                "/api/hid/events/send_mouse_wheel",
                params={"delta_x": str(chunk_x), "delta_y": str(chunk_y)},
            )

    async def _release_all_locked(self) -> None:
        candidates = list(dict.fromkeys([*self._held_keys, *US_MODIFIER_CODES]))
        failed = await self._release_keys_best_effort(candidates)
        if failed:
            raise RuntimeError(
                f"release_all failed for key(s): {', '.join(failed)}; state uncertain"
            )

    async def send_keys_direct(self, keys: list[str], *, hold_ms: int = 50) -> None:
        """Send a key or modifier chord with policy enforcement & guaranteed tracking."""
        normalized = [normalize_key_code(k) for k in keys if k.strip()]
        if not normalized:
            raise PreDispatchError("keys must be non-empty")
        self._check_key_policy(normalized)
        hold_s = max(0.0, min(10.0, hold_ms / 1000.0))
        async with self._lock:
            await self._ensure_session_locked()
            if len(normalized) == 1:
                await self._send_key_press_locked(normalized[0], (), hold_s)
            else:
                await self._send_key_press_locked(
                    normalized[-1], tuple(normalized[:-1]), hold_s
                )

    async def type_text_direct(self, text: str, *, press_enter: bool = False) -> None:
        """Type US ASCII text reliably with pre-dispatch key tracking & bounded length."""
        if len(text) > 2000:
            raise PreDispatchError("type_text exceeds 2000-character safety bound")
        # Enforce blocked_keys policy BEFORE sending a single key-down.
        planned_keys: list[str] = []
        for ch in text:
            mapping = _CHAR_TO_KEY.get(ch)
            if mapping is not None:
                code, need_shift = mapping
                planned_keys.append(code)
                if need_shift:
                    planned_keys.append("ShiftLeft")
        if press_enter:
            planned_keys.append("Enter")
        if planned_keys:
            self._check_key_policy(planned_keys)
        async with self._lock:
            await self._ensure_session_locked()
            shift_down = False
            active_key: str | None = None
            primary_exc: BaseException | None = None
            try:
                for ch in text:
                    mapping = _CHAR_TO_KEY.get(ch)
                    if mapping is None:
                        if shift_down:
                            failed = await self._release_keys_best_effort(["ShiftLeft"])
                            if failed:
                                raise RuntimeError("Failed to release ShiftLeft")
                            shift_down = False
                        await self._request_hid_locked(
                            "/api/hid/print",
                            params={"slow": "1"},
                            content=ch.encode("utf-8"),
                            headers={"Content-Type": "text/plain; charset=utf-8"},
                        )
                        continue
                    code, need_shift = mapping
                    if need_shift and not shift_down:
                        self._held_keys.append("ShiftLeft")
                        shift_down = True
                        await self._send_key_event_locked("ShiftLeft", 1)
                    elif not need_shift and shift_down:
                        failed = await self._release_keys_best_effort(["ShiftLeft"])
                        if failed:
                            raise RuntimeError("Failed to release ShiftLeft")
                        shift_down = False
                    active_key = code
                    self._held_keys.append(code)
                    await self._send_key_event_locked(code, 1)
                    await self._send_key_event_locked(code, 0)
                    if code in self._held_keys:
                        self._held_keys.remove(code)
                    active_key = None
                    await asyncio.sleep(0.015)
                if press_enter:
                    if shift_down:
                        failed = await self._release_keys_best_effort(["ShiftLeft"])
                        if failed:
                            raise RuntimeError("Failed to release ShiftLeft")
                        shift_down = False
                    active_key = "Enter"
                    self._held_keys.append("Enter")
                    await self._send_key_event_locked("Enter", 1)
                    await self._send_key_event_locked("Enter", 0)
                    if "Enter" in self._held_keys:
                        self._held_keys.remove("Enter")
                    active_key = None
            except BaseException as exc:
                primary_exc = exc
                raise
            finally:
                cleanup: list[str] = []
                if shift_down:
                    cleanup.append("ShiftLeft")
                if active_key is not None:
                    cleanup.append(active_key)
                if cleanup:
                    failed = await self._release_keys_best_effort(cleanup)
                    if failed and primary_exc is None:
                        raise RuntimeError(
                            f"Failed to release key(s): {', '.join(failed)}"
                        )

    async def click_direct(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        double: bool = False,
        geometry: tuple[int, int] | None = None,
        active_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        if button not in ("left", "right", "middle"):
            raise ValueError(f"unsupported mouse button: {button!r}")
        async with self._lock:
            await self._ensure_session_locked()
            await self._send_mouse_move_locked(
                x, y, geometry=geometry, active_rect=active_rect
            )
            await asyncio.sleep(0.04)
            await self._send_mouse_button_locked(button, double=double)

    async def scroll_direct(
        self,
        delta_y: int,
        delta_x: int = 0,
        *,
        x: int | None = None,
        y: int | None = None,
    ) -> None:
        async with self._lock:
            await self._ensure_session_locked()
            if x is not None and y is not None:
                await self._send_mouse_move_locked(x, y)
                await asyncio.sleep(0.03)
            await self._send_scroll_locked(delta_x, delta_y)

    async def release_all_direct(self) -> None:
        async with self._lock:
            await self._ensure_session_locked()
            await self._release_all_locked()
