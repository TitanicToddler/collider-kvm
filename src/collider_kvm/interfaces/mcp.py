"""Narrow legacy MCP 2025-11-25 stdio bridge; host RPC is the only authority.

No SDK/conformance or current stateless-protocol claim. Unknown server/discover
returns -32601 so clients supporting the legacy fallback can initialize.
"""

import asyncio
import base64
import json
import sys
from pathlib import Path
from typing import Any

from collider_kvm.agent.planning import json_object
from collider_kvm.interfaces.local import call
from collider_kvm.runtime.job import Command

PROTOCOL_VERSION = "2025-11-25"
METHODS = ("run", "status", "pause", "resume", "cancel", "observe", "action")


def tools() -> list[dict[str, object]]:
    schema = Command.model_json_schema()
    result: list[dict[str, object]] = []
    for method in METHODS:
        fields = ["request_id"] + (
            ["proposal", "observation_id"] if method == "action" else []
        )
        shape: dict[str, object] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {key: schema["properties"][key] for key in fields},
            "required": fields,
        }
        if method == "action":
            shape["$defs"] = schema["$defs"]
            shape["properties"] = {
                "request_id": schema["properties"]["request_id"],
                "proposal": {"$ref": "#/$defs/ActionProposal"},
                "observation_id": {"type": "string", "minLength": 1, "maxLength": 1024},
            }
        result.append(
            {
                "name": method,
                "description": f"{method} the bound offline job; cannot grant host approval.",
                "inputSchema": shape,
            }
        )
    return result


class Bridge:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.initialized = False
        self.negotiated = False

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, object]:
        if method == "server/discover":
            raise LookupError("legacy server")
        if method == "initialize" and not self.negotiated:
            if (
                not isinstance(params.get("protocolVersion"), str)
                or not isinstance(params.get("capabilities"), dict)
                or not isinstance(params.get("clientInfo"), dict)
            ):
                raise ValueError("invalid initialization")
            self.negotiated = True
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "collider-kvm-local", "version": "0.1.0"},
            }
        if not self.initialized:
            raise ValueError("initialize and initialized notification required")
        if method == "ping":
            return {}
        if method == "tools/list":
            if params:
                raise ValueError("no pagination")
            return {"tools": tools()}
        if method != "tools/call":
            raise LookupError("unknown method")
        if (
            set(params) - {"name", "arguments", "_meta"}
            or params.get("name") not in METHODS
            or not isinstance(params.get("arguments"), dict)
        ):
            raise ValueError("invalid tool call")
        arguments = params["arguments"]
        if "method" in arguments or "schema_version" in arguments:
            raise ValueError("unexpected tool arguments")
        command = Command.model_validate_json(
            json.dumps({**arguments, "method": params["name"]})
        )
        result = await call(self.path, command)
        content: list[dict[str, object]] = []
        if command.method == "observe" and "image_png" in result:
            encoded = result.pop("image_png")
            if not isinstance(encoded, str):
                raise ValueError("invalid frame")
            content.append(
                {
                    "type": "image",
                    "mimeType": "image/png",
                    "data": base64.b64encode(
                        base64.urlsafe_b64decode(encoded)
                    ).decode(),
                }
            )
        content.append(
            {"type": "text", "text": json.dumps(result, separators=(",", ":"))}
        )
        return {
            "content": content,
            "structuredContent": result,
            "isError": "code" in result,
        }


async def stdio(path: Path) -> int:
    bridge = Bridge(path)
    reader = asyncio.StreamReader(limit=65_537)
    loop = asyncio.get_running_loop()
    transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    output_lock = asyncio.Lock()
    active: dict[str | int, asyncio.Task[None]] = {}
    seen: set[str | int] = set()

    async def write(value: dict[str, object]) -> None:
        encoded = json.dumps(value, separators=(",", ":")).encode() + b"\n"
        async with output_lock:
            # stdout is exclusively newline-delimited JSON-RPC.
            await asyncio.to_thread(sys.stdout.buffer.write, encoded)
            await asyncio.to_thread(sys.stdout.buffer.flush)

    async def process(
        identifier: str | int, method: str, params: dict[str, Any]
    ) -> None:
        try:
            result = await bridge.request(method, params)
            response: dict[str, object] = {
                "jsonrpc": "2.0",
                "id": identifier,
                "result": result,
            }
        except asyncio.CancelledError:
            return  # Closing host RPC interrupts any in-flight manual operation.
        except Exception as error:
            code = -32601 if isinstance(error, LookupError) else -32602
            response = {
                "jsonrpc": "2.0",
                "id": identifier,
                "error": {
                    "code": code,
                    "message": "Unknown method"
                    if code == -32601
                    else "Invalid or unavailable request",
                },
            }
        await write(response)

    try:
        while True:
            try:
                raw = await reader.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    raise ValueError("unterminated message")
                data = json_object(raw)
                if (
                    set(data) - {"jsonrpc", "id", "method", "params"}
                    or data.get("jsonrpc") != "2.0"
                    or not isinstance(data.get("method"), str)
                    or not isinstance(data.get("params", {}), dict)
                ):
                    raise ValueError("invalid request")
                method, params = data["method"], data.get("params", {})
                if "id" not in data:
                    if method == "notifications/initialized" and bridge.negotiated:
                        bridge.initialized = True
                    elif method == "notifications/cancelled":
                        identifier = params.get("requestId")
                        if type(identifier) in (str, int) and identifier in active:
                            active[identifier].cancel()
                    continue
                identifier = data["id"]
                if (
                    type(identifier) not in (str, int)
                    or len(str(identifier)) > 128
                    or identifier in seen
                    or len(seen) >= 256
                    or len(active) >= 8
                ):
                    raise ValueError("request ID/session limit")
                seen.add(identifier)
                # Initialize must finish before the next initialized notification.
                if method == "initialize":
                    await process(identifier, method, params)
                else:
                    task = asyncio.create_task(process(identifier, method, params))
                    active[identifier] = task

                    def finished(
                        done: asyncio.Task[None], key: str | int = identifier
                    ) -> None:
                        active.pop(key, None)
                        if not done.cancelled():
                            done.exception()

                    task.add_done_callback(finished)
            except (ValueError, TypeError, RecursionError):
                await write(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Invalid request or session limit",
                        },
                    }
                )
                break
    finally:
        transport.close()
        for task in tuple(active.values()):
            task.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)
    return 0
