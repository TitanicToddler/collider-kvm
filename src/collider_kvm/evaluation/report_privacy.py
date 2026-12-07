"""Read-only bounded evidence paths and output-time privacy for local reports."""

import fnmatch
import json
import math
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import Field

from collider_kvm.contracts.base import ContractModel

MAX_BYTES = 32 * 1024 * 1024
MAX_SPEC_BYTES = 1024 * 1024


class ReportError(ValueError):
    """Invalid or inaccessible report input; never echo source values publicly."""


def no_links(path: Path) -> Path:
    if ".." in path.parts:
        raise ReportError("parent traversal is not permitted")
    absolute = path.absolute()
    for parent in (*reversed(absolute.parents), absolute):
        if parent.is_symlink():
            raise ReportError("symlink evidence/output paths are not permitted")
    return absolute


def _regular_bytes(root: Path, parts: tuple[str, ...], limit: int) -> bytes:
    if not parts:
        raise ReportError("regular file path required")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = child
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > limit:
                raise ReportError("input is nonregular or too large")
            value = stream.read(limit + 1)
    finally:
        os.close(directory)
    if len(value) > limit:
        raise ReportError("input exceeds read limit")
    return value


def spec_bytes(path: Path) -> bytes:
    """Allow private specs anywhere; walk every component without aliases."""
    absolute = no_links(path)
    return _regular_bytes(Path(absolute.anchor), absolute.parts[1:], MAX_SPEC_BYTES)


class EvidenceTree:
    def __init__(self, root: Path) -> None:
        self.root = no_links(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ReportError("evidence root is not a directory")
        self.receipts: dict[str, str] = {}

    def path(self, relative: str) -> Path:
        parts = PurePosixPath(relative)
        if (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", relative)
            or parts.is_absolute()
            or any(p in {"", ".", ".."} for p in relative.split("/"))
        ):
            raise ReportError("invalid relative evidence path")
        path = no_links(self.root / relative)
        if not path.is_relative_to(self.root):
            raise ReportError("evidence path escaped its root")
        return path

    def bytes(self, relative: str) -> bytes:
        import hashlib

        self.path(relative)
        # Traverse with directory handles and O_NOFOLLOW as well as checking
        # labels. A source child symlink cannot redirect the actual read.
        value = _regular_bytes(self.root, tuple(relative.split("/")), MAX_BYTES)
        self.receipts[relative] = hashlib.sha256(value).hexdigest()
        return value

    def json(self, relative: str) -> Any:
        return strict_json(self.bytes(relative))


def strict_json(value: bytes | str) -> Any:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in items:
            if key in result:
                raise ReportError("duplicate JSON key")
            result[key] = item
        return result

    def constant(value: str) -> None:
        raise ReportError("nonfinite JSON number")

    def finite_float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ReportError("nonfinite JSON number")
        return number

    return json.loads(
        value,
        object_pairs_hook=pairs,
        parse_constant=constant,
        parse_float=finite_float,
    )


class Privacy(ContractModel):
    literals: tuple[str, ...] = Field(default=(), max_length=64)
    suppress_fields: tuple[str, ...] = (
        "goal",
        "password",
        "secret",
        "api_key",
        "credential",
        "image_png",
        "target_state_json",
    )
    suppress_paths: tuple[str, ...] = Field(default=(), max_length=64)
    private_evidence_links: bool = False

    def text(self, value: Any) -> str:
        text = str(value)
        # Replacement cannot expand or introduce a configured literal forever.
        replacement = "" if any("█" in item for item in self.literals) else "█"
        for _ in range(len(text) + 1):
            previous = text
            for literal in sorted(self.literals, key=len, reverse=True):
                if not literal or len(literal) > 1024:
                    raise ReportError(
                        "redaction literals must contain 1..1024 characters"
                    )
                text = re.sub(
                    re.escape(literal), lambda _: replacement, text, flags=re.I
                )
            if text == previous:
                return text
        raise ReportError("redaction did not converge")

    def scrub(self, value: Any, *, field: str = "") -> Any:
        if field.casefold() in {s.casefold() for s in self.suppress_fields}:
            return "█"
        if isinstance(value, dict):
            result = {}
            for index, (key, item) in enumerate(value.items()):
                name = self.text(key)
                while name in result:
                    name += f"#{index}"
                result[name] = self.scrub(item, field=key)
            return result
        if isinstance(value, (list, tuple)):
            return [self.scrub(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if isinstance(value, float) and not math.isfinite(value):
                raise ReportError("nonfinite derived metric")
            return self.text(value) if self.text(value) != str(value) else value
        return value

    def reference(self, tree: EvidenceTree, relative: str, kind: str) -> dict[str, Any]:
        result: dict[str, Any] = {
            "kind": kind,
            "status": "unavailable",
            "path": None,
            "href": None,
        }
        try:
            path = tree.path(relative)
            if (
                self.text(relative) != relative
                or self.text(str(path)) != str(path)
                or any(fnmatch.fnmatchcase(relative, p) for p in self.suppress_paths)
                or "path" in {field.casefold() for field in self.suppress_fields}
            ):
                result["status"] = "suppressed"
                return result
            result["path"] = relative
            if path.is_file():
                result["status"] = "private_available"
                # No image/database/HTML/raw-log exports or executable links.
                if self.private_evidence_links and path.suffix in {".json", ".jsonl"}:
                    result["href"] = path.as_uri()
        except (OSError, ReportError):
            result["status"] = "blocked"
        return result

    def receipt(self, tree: EvidenceTree, relative: str, digest: str) -> dict[str, Any]:
        reference = self.reference(tree, relative, "source read")
        available = reference["status"] == "private_available"
        return {
            "status": "read" if available else reference["status"],
            "path": reference["path"] if available else None,
            "sha256": digest if available else None,
        }
