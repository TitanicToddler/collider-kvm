"""Adapter-owned harness seam for the shared suite in test_backend_contract.py.

Implement a fresh async context manager factory for each adapter. Enter and exit
it inside each scenario so resource creation, use, and cleanup share one event
loop. Harness controls are not part of Backend and must never reach the agent.
Use disposable targets.
"""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from io import BytesIO

from PIL import Image

from collider_kvm.contracts import Backend, CoordinateTransform, Observation, Operation


def assert_preview_image(observation: Observation) -> None:
    """Verify PNG integrity, decode pixels, and check the declared preview size.

    ``Image.open`` only reads enough headers to identify an image. ``verify``
    checks PNG chunks/checksums but does not decompress pixel data, so reopen and
    ``load`` as well. Keep this decoder in the dev-only conformance harness.
    """
    try:
        with Image.open(BytesIO(observation.image_png), formats=["PNG"]) as image:
            assert image.format == "PNG"
            image.verify()
        with Image.open(BytesIO(observation.image_png), formats=["PNG"]) as image:
            image.load()
            decoded_size = image.size
    except (OSError, SyntaxError, ValueError) as error:
        raise AssertionError(
            "observation preview must be a complete, decodable PNG"
        ) from error
    preview = observation.geometry.preview
    assert decoded_size == (preview.width, preview.height), (
        f"decoded PNG size {decoded_size} differs from declared preview "
        f"{(preview.width, preview.height)}"
    )


@dataclass(frozen=True)
class BackendHarness:
    backend: Backend
    safe_operation: Operation
    # Optional test-only controls; skipped coverage must be recorded for hardware.
    reconnect: Callable[[], Awaitable[None]] | None = None
    resize: Callable[[CoordinateTransform], Awaitable[None]] | None = None
    disconnect: Callable[[], Awaitable[None]] | None = None

    async def observe(self) -> Observation:
        """Check every capture used by the shared suite, including resize paths."""
        observation = await self.backend.observe()
        assert_preview_image(observation)
        return observation


BackendFactory = Callable[[], AbstractAsyncContextManager[BackendHarness]]
