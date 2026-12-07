"""Host authorization for the explicitly safe synthetic fixture in older tests."""

from typing import Any

from collider_kvm.contracts import Backend
from collider_kvm.control import OperatorContext
from collider_kvm.journal import Journal
from collider_kvm.runtime import StepResult, execute_step
from collider_kvm.runtime.durable import DurableExecutor


def fixture_operator(target_id: str) -> OperatorContext:
    return OperatorContext(
        target_id=target_id,
        phase="synthetic fixture",
        resource="disposable fixture",
        nondestructive=True,
    )


async def fixture_step(**kwargs: Any) -> StepResult:
    backend: Backend = kwargs["backend"]
    return await execute_step(
        **kwargs, operator=fixture_operator((await backend.status()).target_id)
    )


class FixtureExecutor(DurableExecutor):
    def __init__(self, journal: Journal, backend: Backend) -> None:
        super().__init__(
            journal, backend, operator=fixture_operator(journal.state().target_id)
        )
