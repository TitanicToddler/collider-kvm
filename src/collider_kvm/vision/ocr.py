"""Local CPU OCR, dirty-region diffing, and ROI cropping for low-token KVM control.

Uses `rapidocr-onnxruntime` lazily when installed so core offline tests stay
dependency-light while RM10 hardware runs get fast, zero-cloud-cost OCR.
"""

from __future__ import annotations

import difflib
import importlib
import io
import re
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageChops


@dataclass(frozen=True)
class TextElement:
    text: str
    confidence: float
    x: int
    y: int
    w: int
    h: int
    cx: int
    cy: int

    def to_compact(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "cx": self.cx,
            "cy": self.cy,
            "box": [self.x, self.y, self.w, self.h],
            "conf": round(self.confidence, 2),
        }


def compute_dirty_bbox(
    before_jpeg: bytes,
    after_jpeg: bytes,
    *,
    pixel_threshold: int = 18,
    pad: int = 32,
    max_area_ratio: float = 0.35,
) -> tuple[int, int, int, int] | None:
    """Compute native-pixel bounding box of changed pixels between two frames.

    Returns (x, y, w, h) if a localized region changed (<= max_area_ratio of frame),
    or None if frames are identical or the change spans most of the screen.
    """
    with (
        Image.open(io.BytesIO(before_jpeg)) as img_a,
        Image.open(io.BytesIO(after_jpeg)) as img_b,
    ):
        if img_a.size != img_b.size:
            return None
        orig_w, orig_h = img_a.size
        thumb_w = min(640, orig_w)
        thumb_h = max(1, round(orig_h * (thumb_w / orig_w)))
        gray_a = img_a.convert("L").resize(
            (thumb_w, thumb_h), Image.Resampling.BILINEAR
        )
        gray_b = img_b.convert("L").resize(
            (thumb_w, thumb_h), Image.Resampling.BILINEAR
        )
        diff = ImageChops.difference(gray_a, gray_b)
        mask = diff.point(lambda p: 255 if p >= pixel_threshold else 0)
        bbox = mask.getbbox()
        if bbox is None:
            return None
        bx0, by0, bx1, by1 = bbox
        scale_x = orig_w / thumb_w
        scale_y = orig_h / thumb_h
        x0 = max(0, int(bx0 * scale_x) - pad)
        y0 = max(0, int(by0 * scale_y) - pad)
        x1 = min(orig_w, int(bx1 * scale_x) + pad)
        y1 = min(orig_h, int(by1 * scale_y) + pad)
        w = max(1, x1 - x0)
        h = max(1, y1 - y0)
        if (w * h) / (orig_w * orig_h) > max_area_ratio:
            return None
        return (x0, y0, w, h)


class LocalOCREngine:
    """Lazy-loaded local RapidOCR wrapper with downscaled full-frame speed & native coords."""

    def __init__(self) -> None:
        self._engine: Any | None = None

    def _get_engine(self) -> Any:
        if self._engine is None:
            rapidocr_mod: Any = importlib.import_module("rapidocr_onnxruntime")
            self._engine = rapidocr_mod.RapidOCR()
        return self._engine

    def extract(
        self,
        image_bytes: bytes,
        *,
        region: tuple[int, int, int, int] | None = None,
        min_confidence: float = 0.5,
        ocr_max_width: int = 1600,
    ) -> list[TextElement]:
        """Extract text boxes in full-screen native pixel coordinates, sorted top-to-bottom."""
        offset_x, offset_y = 0, 0
        scale_x, scale_y = 1.0, 1.0
        raw_for_ocr = image_bytes

        with Image.open(io.BytesIO(image_bytes)) as img:
            work = img.convert("RGB")
            if region is not None:
                rx, ry, rw, rh = region
                x0 = max(0, min(work.width - 1, rx))
                y0 = max(0, min(work.height - 1, ry))
                x1 = max(x0 + 1, min(work.width, rx + rw))
                y1 = max(y0 + 1, min(work.height, ry + rh))
                work = work.crop((x0, y0, x1, y1))
                offset_x, offset_y = x0, y0
            if ocr_max_width > 0 and work.width > ocr_max_width:
                orig_w, orig_h = work.size
                new_w = ocr_max_width
                new_h = max(1, round(orig_h * (new_w / orig_w)))
                scale_x = orig_w / new_w
                scale_y = orig_h / new_h
                work = work.resize((new_w, new_h), Image.Resampling.LANCZOS)
            if region is not None or scale_x != 1.0:
                buf = io.BytesIO()
                work.save(buf, format="JPEG", quality=90)
                raw_for_ocr = buf.getvalue()

        engine = self._get_engine()
        result, _ = engine(raw_for_ocr)
        if not result:
            return []

        elements: list[TextElement] = []
        for entry in result:
            if len(entry) < 3:
                continue
            box, text, score = entry[0], str(entry[1]).strip(), float(entry[2])
            if not text or score < min_confidence:
                continue
            xs = [float(pt[0]) * scale_x for pt in box]
            ys = [float(pt[1]) * scale_y for pt in box]
            x_min = round(min(xs)) + offset_x
            y_min = round(min(ys)) + offset_y
            x_max = round(max(xs)) + offset_x
            y_max = round(max(ys)) + offset_y
            w = max(1, x_max - x_min)
            h = max(1, y_max - y_min)
            elements.append(
                TextElement(
                    text=text,
                    confidence=score,
                    x=x_min,
                    y=y_min,
                    w=w,
                    h=h,
                    cx=x_min + w // 2,
                    cy=y_min + h // 2,
                )
            )
        elements.sort(key=lambda el: (el.y // 16, el.x))
        return elements


_OCR_LOOKALIKE_TABLE = str.maketrans({"0": "o", "1": "l", "i": "l", "5": "s"})


def _ocr_norm(text: str) -> str:
    return text.lower().replace(" ", "").translate(_OCR_LOOKALIKE_TABLE)


_NEGATION_PREFIXES: tuple[str, ...] = (
    "do not ",
    "don't ",
    "dont ",
    "not ",
    "no ",
    "never ",
    "cancel ",
)


def _is_negated_match(needle: str, candidate_lower: str) -> bool:
    """Reject negated UI labels (e.g. 'Do not save', 'Don’t Save', 'Unsaved') when querying affirmative text."""
    norm_needle = needle.replace("\u2019", "'")
    norm_cand = candidate_lower.replace("\u2019", "'")
    if any(norm_needle.startswith(p.strip()) for p in _NEGATION_PREFIXES):
        return False
    compact_needle = norm_needle.replace(" ", "")
    compact_cand = norm_cand.replace(" ", "")
    for prefix in _NEGATION_PREFIXES:
        if f"{prefix}{norm_needle}" in norm_cand:
            return True
        if f"{prefix.replace(' ', '')}{compact_needle}" in compact_cand:
            return True
    # Word-bounded "un<needle>" check avoids false positives like "Run Setup" -> "unsetup".
    if re.search(rf"(?<!\w)un{re.escape(norm_needle)}", norm_cand):
        return True
    return False


def find_matching_elements(
    elements: list[TextElement],
    query: str,
    *,
    fuzzy: bool = False,
) -> list[TextElement]:
    """Find matching OCR elements.

    Default (`fuzzy=False`) uses strict precedence suitable for clicks & assertions:
      1. Case-insensitive exact match.
      2. Word-boundary match (rejects 'OK' inside 'Bookmarks', 'Boot' inside 'Reboot',
         or 'Save' inside 'Do not save' / 'Don't Save').
      3. Multi-word spaceless UEFI/BIOS label match (e.g. 'EZ Mode' -> 'EzMode(F7)'),
         still enforcing negation exclusion and non-alphanumeric boundaries.

    When `fuzzy=True` (opt-in for discovery), also allows OCR-lookalike normalization
    (0<->o, 1<->l<->i, 5<->s) and high-similarity ratio (>= 0.85), still rejecting
    negated variants.
    """
    needle = query.strip().lower()
    if not needle:
        return []

    exact = [el for el in elements if el.text.strip().lower() == needle]
    if exact:
        return exact

    wb_pattern = re.compile(rf"(?<!\w){re.escape(needle)}(?!\w)")
    wb_hits = [
        el
        for el in elements
        if wb_pattern.search(el.text.lower())
        and not _is_negated_match(needle, el.text.lower())
    ]
    if wb_hits:
        return wb_hits

    compact = needle.replace(" ", "")
    if " " in needle and len(compact) >= 4:
        compact_boundary = re.compile(rf"(?<![a-z0-9]){re.escape(compact)}(?![a-z0-9])")
        compact_hits = [
            el
            for el in elements
            if not _is_negated_match(needle, el.text.lower())
            and (
                compact_boundary.search(el.text.lower().replace(" ", "")) is not None
                or el.text.lower().replace(" ", "").startswith(compact)
            )
        ]
        if compact_hits:
            return compact_hits

    if not fuzzy:
        return []

    norm_needle = _ocr_norm(needle)
    norm_hits = [
        el
        for el in elements
        if norm_needle in _ocr_norm(el.text)
        and not _is_negated_match(needle, el.text.lower())
    ]
    if norm_hits:
        return norm_hits
    if len(norm_needle) >= 4:
        scored: list[tuple[float, TextElement]] = []
        for el in elements:
            if _is_negated_match(needle, el.text.lower()):
                continue
            norm_el = _ocr_norm(el.text)
            ratio = difflib.SequenceMatcher(None, norm_needle, norm_el).ratio()
            if ratio >= 0.85:
                scored.append((ratio, el))
        if scored:
            scored.sort(key=lambda pair: pair[0], reverse=True)
            return [el for _, el in scored]
    return []


def diff_elements(
    before: list[TextElement], after: list[TextElement]
) -> dict[str, list[dict[str, Any]]]:
    """Compute compact added/removed text lines between two frames."""
    before_set = {(el.text, el.cx // 24, el.cy // 24) for el in before}
    after_set = {(el.text, el.cx // 24, el.cy // 24) for el in after}
    added = [
        el.to_compact()
        for el in after
        if (el.text, el.cx // 24, el.cy // 24) not in before_set
    ]
    removed = [
        el.to_compact()
        for el in before
        if (el.text, el.cx // 24, el.cy // 24) not in after_set
    ]
    return {"added": added[:40], "removed": removed[:20]}


def encode_jpeg(
    image_bytes: bytes,
    *,
    max_width: int = 1280,
    region: tuple[int, int, int, int] | None = None,
    quality: int = 80,
) -> tuple[bytes, int, int]:
    """Optionally crop and downscale a frame to a token-efficient JPEG."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        work = img.convert("RGB")
        if region is not None:
            rx, ry, rw, rh = region
            x0 = max(0, min(work.width - 1, rx))
            y0 = max(0, min(work.height - 1, ry))
            x1 = max(x0 + 1, min(work.width, rx + rw))
            y1 = max(y0 + 1, min(work.height, ry + rh))
            work = work.crop((x0, y0, x1, y1))
        if max_width > 0 and work.width > max_width:
            new_h = max(1, round(work.height * (max_width / work.width)))
            work = work.resize((max_width, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        work.save(buf, format="JPEG", quality=quality)
        return buf.getvalue(), work.width, work.height


def encode_roi_crop(
    image_bytes: bytes,
    element: TextElement,
    *,
    pad: int = 20,
    max_width: int = 640,
    quality: int = 85,
) -> tuple[bytes, int, int]:
    """Crop a tight JPEG around one TextElement for ultra-low-token character verification."""
    region = (
        max(0, element.x - pad),
        max(0, element.y - pad),
        element.w + 2 * pad,
        element.h + 2 * pad,
    )
    return encode_jpeg(image_bytes, max_width=max_width, region=region, quality=quality)
