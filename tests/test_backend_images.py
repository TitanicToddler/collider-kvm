"""Conformance image checks must inspect PNG integrity and decoded pixels."""

import struct
import zlib
from datetime import UTC, datetime
from io import BytesIO

import pytest
from PIL import Image

from collider_kvm.contracts import (
    CaptureMetadata,
    CoordinateTransform,
    Dimensions,
    Observation,
)
from tests.backend_harness import assert_preview_image


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def png(width: int, height: int, *, compressed_pixels: bytes | None = None) -> bytes:
    """Build independent PNG fixtures, retaining valid CRCs for decoder tests."""
    if compressed_pixels is None:
        scanline = b"\x00" + b"\x10\x20\x30" * width
        compressed_pixels = zlib.compress(scanline * height)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", header)
        + png_chunk(b"IDAT", compressed_pixels)
        + png_chunk(b"IEND", b"")
    )


def image_observation(
    image_png: bytes, *, preview: tuple[int, int] = (3, 2)
) -> Observation:
    return Observation(
        observation_id="image-observation",
        target_id="image-target",
        connection_generation=1,
        received_at=datetime.now(UTC),
        capture=CaptureMetadata(provenance="adapter"),
        geometry=CoordinateTransform(
            native=Dimensions(width=9, height=7),
            preview=Dimensions(width=preview[0], height=preview[1]),
        ),
        image_ref="opaque:image-fixture",
        image_png=image_png,
    )


@pytest.mark.parametrize("size", [(1, 1), (3, 2), (1, 7), (9, 1)])
def test_decoded_png_matches_preview_rather_than_native(
    size: tuple[int, int],
) -> None:
    assert_preview_image(image_observation(png(*size), preview=size))


@pytest.mark.parametrize("data", [b"not-a-png", b"\x89PNG\r\n\x1a\n"])
def test_invalid_png_is_rejected(data: bytes) -> None:
    with pytest.raises(AssertionError, match="complete, decodable PNG"):
        assert_preview_image(image_observation(data))


@pytest.mark.parametrize("format_name", ["GIF", "JPEG"])
def test_non_png_with_matching_dimensions_is_rejected(format_name: str) -> None:
    encoded = BytesIO()
    with Image.new("RGB", (3, 2)) as image:
        image.save(encoded, format=format_name)
    with pytest.raises(AssertionError, match="complete, decodable PNG"):
        assert_preview_image(image_observation(encoded.getvalue()))


@pytest.mark.parametrize("length", [40, -6])
def test_truncated_png_is_rejected(length: int) -> None:
    data = png(3, 2)[:length]
    with pytest.raises(AssertionError, match="complete, decodable PNG"):
        assert_preview_image(image_observation(data))


@pytest.mark.parametrize(
    "compressed_pixels",
    [b"not-zlib", zlib.compress((b"\x05" + b"\x00" * 6) * 2)],
    ids=["invalid-zlib-stream", "invalid-scanline-filter"],
)
def test_valid_chunks_with_corrupt_pixels_require_actual_decoding(
    compressed_pixels: bytes,
) -> None:
    data = png(2, 2, compressed_pixels=compressed_pixels)
    # The header is coherent and every checksum is valid. verify() alone misses
    # corrupt compressed pixels, so the shared helper must actually call load().
    with Image.open(BytesIO(data), formats=["PNG"]) as image:
        image.verify()
    with pytest.raises(AssertionError, match="complete, decodable PNG"):
        assert_preview_image(image_observation(data, preview=(2, 2)))


def test_png_with_invalid_chunk_checksum_is_rejected() -> None:
    data = png(3, 2)
    # Corrupt the IDAT checksum without changing its valid compressed pixels.
    checksum_end = len(data) - len(png_chunk(b"IEND", b""))
    corrupt = (
        data[: checksum_end - 1]
        + bytes([data[checksum_end - 1] ^ 1])
        + data[checksum_end:]
    )
    with pytest.raises(AssertionError, match="complete, decodable PNG"):
        assert_preview_image(image_observation(corrupt))


@pytest.mark.parametrize("actual_size", [(2, 3), (4, 2), (3, 3), (9, 7)])
def test_decoded_png_dimension_mismatch_is_rejected(
    actual_size: tuple[int, int],
) -> None:
    with pytest.raises(AssertionError, match="differs from declared preview"):
        assert_preview_image(image_observation(png(*actual_size)))
