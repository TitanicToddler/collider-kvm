"""Small CLI: each command attaches to an explicitly selected private host."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

from collider_kvm.agent.planning import json_object
from collider_kvm.contracts import ActionProposal
from collider_kvm.interfaces.host import serve
from collider_kvm.interfaces.local import call
from collider_kvm.runtime.job import Command


def main() -> int:
    parser = argparse.ArgumentParser(prog="collider-kvm")
    sub = parser.add_subparsers(dest="method", required=True)
    for method in (
        "run",
        "status",
        "pause",
        "resume",
        "cancel",
        "observe",
        "action",
        "host",
        "mcp",
    ):
        item = sub.add_parser(method)
        item.add_argument("--socket", type=Path, required=True)
        if method == "host":
            item.add_argument("--config", type=Path, required=True)
        elif method != "mcp":
            item.add_argument("--request-id", default=None)
        if method == "action":
            item.add_argument("--observation-id", required=True)
            item.add_argument(
                "--proposal", required=True, help="strict ActionProposal JSON"
            )
    args = parser.parse_args()
    try:
        if args.method == "host":
            asyncio.run(serve(args.config, args.socket))
            return 0
        if args.method == "mcp":
            from collider_kvm.interfaces.mcp import stdio

            return asyncio.run(stdio(args.socket))
        command = Command(
            method=args.method,
            request_id=args.request_id or uuid4().hex,
            proposal=ActionProposal.model_validate_json(
                json.dumps(json_object(args.proposal))
            )
            if args.method == "action"
            else None,
            observation_id=args.observation_id if args.method == "action" else None,
        )
        result = asyncio.run(call(args.socket, command))
        print(json.dumps(result, separators=(",", ":")))
        return 1 if "code" in result else 0
    except (Exception, KeyboardInterrupt):
        print('{"code":"invalid_or_unavailable_request"}', file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
