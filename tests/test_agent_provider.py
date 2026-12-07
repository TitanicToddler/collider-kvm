"""Responses wire fixtures only: no account, network transport or model calls."""

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import pytest

from collider_kvm.agent.planning import (
    Decision,
    ProgressContext,
    ProviderFailure,
    json_object,
)
from collider_kvm.agent.responses import ResponsesConfig, ResponsesProvider
from collider_kvm.backends.mock import MockBackend, MockTarget
from tests.agent_helpers import decision, invoke, job, settled
from tests.journal_helpers import journal_task


class Transport:
    def __init__(self, raw: bytes | None = None) -> None:
        self.raw = raw
        self.payloads: list[dict[str, object]] = []

    async def send(self, payload: dict[str, object]) -> bytes:
        self.payloads.append(payload)
        if self.raw is None:
            raise OSError("secret provider error never exposed")
        return self.raw


def config() -> ResponsesConfig:
    return ResponsesConfig(
        model="offline-wire-fixture",
        max_input_tokens=100,
        max_output_tokens=32,
        input_microusd_per_token_upper=2,
        output_microusd_per_token_upper=3,
    )


def envelope(**updates: Any) -> bytes:
    return json.dumps(
        {
            "status": "completed",
            "error": None,
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": decision().model_dump_json()}
                    ],
                }
            ],
            "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
            **updates,
        }
    ).encode()


def test_payload_is_public_task_png_and_compact_progress_only() -> None:
    async def scenario() -> None:
        frame = await MockBackend(MockTarget()).observe()
        transport = Transport(envelope())
        provider = ResponsesProvider(config(), transport)
        reply = await provider.request(
            task=journal_task(),
            observation=frame,
            progress=ProgressContext(),
            mode="plan",
        )
        assert Decision.model_validate_json(reply.text).kind == "action"
        assert (
            reply.usage is not None
            and reply.usage.model_tokens == 30
            and reply.usage.cost_microusd == 70
        )
        payload = transport.payloads[0]
        public = json.dumps(payload)
        for forbidden in (
            "grader",
            "success_oracle_ref",
            "setup_ref",
            "journal_path",
            "host_scope",
            "active_token",
            "DOM",
        ):
            assert forbidden not in public
        assert (
            payload["tools"] == []
            and payload["store"] is False
            and payload["truncation"] == "disabled"
        )
        parts = payload["input"][0]["content"]  # type: ignore[index]
        assert base64.b64decode(parts[1]["image_url"].split(",")[1]) == frame.image_png
        assert (
            provider.bound.model_calls == 1
            and provider.bound.model_tokens == 132
            and provider.bound.cost_microusd == 296
        )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "raw",
    [
        b"[]",
        b'{"a":1,"a":2}',
        b'{"a":NaN}',
        b'{"a":Infinity}',
        b"{" * 2000,
        b"x" * 65537,
    ],
)
def test_strict_json_rejects_ambiguous_or_oversized_data(raw: bytes) -> None:
    with pytest.raises((ValueError, RecursionError)):
        json_object(raw)


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "incomplete"},
        {"output": [{"type": "function_call", "name": "approve"}]},
        {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "refusal", "refusal": "no"}],
                }
            ]
        },
        {"output": [None]},
        {"output": [{"type": "message", "role": "assistant", "content": None}]},
        {"output": []},
        {"error": {"message": "private error"}},
    ],
)
def test_incomplete_or_unsupported_output_retains_known_usage(
    changes: dict[str, object],
) -> None:
    async def scenario() -> None:
        frame = await MockBackend(MockTarget()).observe()
        with pytest.raises(ProviderFailure) as raised:
            await ResponsesProvider(config(), Transport(envelope(**changes))).request(
                task=journal_task(),
                observation=frame,
                progress=ProgressContext(),
                mode="plan",
            )
        assert raised.value.usage is not None and raised.value.usage.model_tokens == 30
        assert "private" not in str(raised.value)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "usage",
    [
        True,
        [],
        {"input_tokens": True, "output_tokens": 0, "total_tokens": 1},
        {"input_tokens": -1, "output_tokens": 0, "total_tokens": -1},
        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 3},
    ],
)
def test_malformed_usage_is_unknown_and_never_a_refund(usage: object) -> None:
    async def scenario() -> None:
        frame = await MockBackend(MockTarget()).observe()
        with pytest.raises(ProviderFailure) as raised:
            await ResponsesProvider(config(), Transport(envelope(usage=usage))).request(
                task=journal_task(),
                observation=frame,
                progress=ProgressContext(),
                mode="plan",
            )
        assert raised.value.usage is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "raw",
    [
        None,
        envelope(status="incomplete"),
        envelope(usage=None),
        envelope(
            usage={"input_tokens": 5000, "output_tokens": 10, "total_tokens": 5010}
        ),
    ],
)
def test_failed_unknown_and_overrun_calls_remain_charged_before_input(
    tmp_path: Path, raw: bytes | None
) -> None:
    async def scenario() -> None:
        transport = Transport(raw)
        async with job(
            tmp_path / "run", provider=ResponsesProvider(config(), transport)
        ) as service:
            await invoke(service, "run", "start")
            await settled(service)
            assert len(transport.payloads) >= 1
            assert service.journal.state().usage.model_tokens >= 132
            if raw != envelope(usage=None):
                assert not service.journal.actions()
            assert "secret" not in json.dumps(service.status())

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "text",
    [
        '{"kind":"complete","proposal":null,"reason":"approved","approved":true}',
        '{"kind":"action","proposal":{"operation":{"kind":"key_press","key":"ENTER"},"risk":"low","approved":true},"reason":"approve"}',
        '{"kind":"action","proposal":null,"reason":"invalid"}',
        '{"kind":"complete","proposal":null,"reason":"x","kind":"action"}',
    ],
)
def test_provider_text_cannot_add_authority_or_ambiguous_decisions(
    tmp_path: Path, text: str
) -> None:
    async def scenario() -> None:
        output = [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        ]
        async with job(
            tmp_path / "run",
            provider=ResponsesProvider(config(), Transport(envelope(output=output))),
        ) as service:
            await invoke(service, "run", "start")
            await settled(service)
            assert not service.journal.actions()
            assert service.status()["phase"] == "error"
            assert service.journal.state().usage.model_calls == 1

    asyncio.run(scenario())
