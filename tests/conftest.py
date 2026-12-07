"""Guard application imports during collection, before per-test socket setup."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest
from pytest_socket import disable_socket

# pytest-socket's per-test hook runs after test modules have been imported.
# Activate the same Python guard before collecting any application/test modules.
disable_socket(allow_unix_socket=True)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tests.backend_harness import BackendFactory


@pytest.fixture(params=["mock", "simulator"])
def backend_factory(request: pytest.FixtureRequest) -> BackendFactory:
    """Override/parametrize this fixture to run the suite against another adapter."""
    # Lazy imports preserve isolated application-import guard regression probes.
    from collider_kvm.contracts import KeyPress
    from tests.backend_harness import BackendHarness

    @asynccontextmanager
    async def factory() -> AsyncIterator[BackendHarness]:
        if request.param == "mock":
            from collider_kvm.backends.mock import MockBackend, MockTarget

            backend = MockBackend(MockTarget())
            yield BackendHarness(
                backend=backend,
                safe_operation=KeyPress(key="ESC"),
                reconnect=backend.reconnect,
                resize=backend.resize,
                disconnect=backend.disconnect,
            )
        elif request.param == "simulator":
            from collider_kvm.simulator import open_simulator

            async with open_simulator() as simulator:
                yield BackendHarness(
                    backend=simulator.backend,
                    safe_operation=KeyPress(key="ESC"),
                    reconnect=simulator.reconnect,
                    resize=simulator.resize,
                    disconnect=simulator.disconnect,
                )
        else:
            raise AssertionError(f"unknown backend factory: {request.param!r}")

    return factory
