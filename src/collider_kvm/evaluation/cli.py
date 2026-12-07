"""Offline matrix runner; outcomes are evidence, not an assumed success rate."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from collider_kvm.agent.planning import json_object
from collider_kvm.evaluation.manifest import EvaluationManifest
from collider_kvm.evaluation.runner import run_campaign, write_json


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    # Refuse to reuse a campaign, including its failures and partial evidence.
    if args.output.exists():
        parser.error("output already exists; choose a fresh private directory")
    raw: bytes | None = None
    try:
        raw = args.manifest.read_bytes()
        # Duplicate keys and nonfinite constants are rejected before model parsing.
        manifest = EvaluationManifest.model_validate_json(json.dumps(json_object(raw)))
    except (OSError, ValueError, ValidationError) as error:
        args.output.mkdir(parents=True)
        evidence = {
            "evaluation_version": "evaluation-v1",
            "status": "error",
            "error_kind": "manifest_schema_or_read",
            "exception": type(error).__name__,
            "manifest_sha256": hashlib.sha256(raw).hexdigest()
            if raw is not None
            else None,
            "retention_review": "2026-10-23",
        }
        write_json(args.output / "admission-error.json", evidence)
        print(json.dumps(evidence))
        return 2
    report = asyncio.run(run_campaign(manifest, args.output))
    print(
        json.dumps(
            {
                "status": report["status"],
                "counts": report["counts"],
                "evidence": str(args.output.resolve()),
                "provider": "offline mock only",
            }
        )
    )
    return 0 if report["status"] == "completed" else 2
