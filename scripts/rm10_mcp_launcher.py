#!/usr/bin/env python3
"""Keychain-backed stdio MCP launcher for GL-RM10 benchmark arms.

Reads the RM10 password from macOS Keychain inside this process and execs the
requested MCP server so credentials never appear in source control, argv, or
benchmark logs. Note that third-party arms (`glassontin`, `kvm-pilot`) and
`collider` receive the password via process environment variables, while
`comet` invokes `security` directly via `password_command`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXTERNAL_ROOT = REPO_ROOT / "runs" / "external-repos"


def _read_keychain_password(service: str, account: str) -> str:
    proc = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        sys.stderr.write(
            f"ERROR: Could not read Keychain item service={service!r} account={account!r}.\n"
            f"Store it once with:\n"
            f"  security add-generic-password -U -s {service} -a {account} -w\n"
        )
        raise SystemExit(2)
    return proc.stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Launch an RM10 MCP server with Keychain auth."
    )
    parser.add_argument(
        "--arm",
        required=True,
        choices=(
            "comet",
            "glassontin",
            "kvm-pilot",
            "collider",
            "collider-vision",
            "collider-ocr",
            "collider-hybrid",
            "collider-full",
        ),
        help="Which MCP server (or Collider ablation profile) to launch.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("COLLIDER_RM10_HOST", ""),
        help="GL-RM10 IP or hostname (or set COLLIDER_RM10_HOST).",
    )
    parser.add_argument("--user", default="admin", help="GL-RM10 username.")
    parser.add_argument(
        "--keychain-service",
        default="collider-kvm-rm10",
        help="macOS Keychain service name holding the RM10 password.",
    )
    parser.add_argument(
        "--ca-file",
        default=os.environ.get("COLLIDER_RM10_CA_FILE", ""),
        help="Optional CA certificate PEM for TLS verification (or COLLIDER_RM10_CA_FILE).",
    )
    parser.add_argument(
        "--allow-hid",
        action="store_true",
        help="Enable HID input tools (for kvm-pilot).",
    )
    parser.add_argument(
        "--allow-insecure-external-tls",
        action="store_true",
        help="Explicitly allow launching external arms that do not verify custom CAs (e.g. glassontin).",
    )
    args = parser.parse_args()

    if not args.host.strip():
        raise SystemExit("ERROR: --host or COLLIDER_RM10_HOST is required.")

    ca_path = Path(args.ca_file).expanduser() if args.ca_file.strip() else None
    if ca_path is not None and not ca_path.is_file():
        raise SystemExit(f"ERROR: --ca-file does not exist: {ca_path}")
    has_ca = ca_path is not None and ca_path.is_file()
    env = os.environ.copy()

    if args.arm == "comet":
        # comet-kvm natively invokes password_command (no secret in config file).
        # Use a PID-isolated config file with 0600 permissions so concurrent launches do not clobber each other.
        cfg_dir = REPO_ROOT / "runs" / "benchmarks" / "comet-configs"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(cfg_dir, 0o700)
        fd, raw_path = tempfile.mkstemp(
            prefix=f"comet-{os.getpid()}-", suffix=".json", dir=cfg_dir
        )
        cfg_path = Path(raw_path)
        comet_entry: dict[str, object] = {
            "url": f"https://{args.host}",
            "username": args.user,
            "password_command": [
                "security",
                "find-generic-password",
                "-s",
                args.keychain_service,
                "-a",
                args.user,
                "-w",
            ],
        }
        if has_ca and ca_path is not None:
            comet_entry["ca_file"] = str(ca_path)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"comets": {"rm10": comet_entry}}, fh, indent=2)
            fh.write("\n")
        os.chmod(cfg_path, 0o600)
        exe = EXTERNAL_ROOT / "comet-kvm-plugin" / ".venv" / "bin" / "comet-kvm"
        os.execvpe(str(exe), [str(exe), "--config", str(cfg_path)], env)

    password = _read_keychain_password(args.keychain_service, args.user)

    if args.arm == "glassontin":
        if not args.allow_insecure_external_tls:
            raise SystemExit(
                "ERROR: The external `glassontin` arm does not accept a custom CA bundle "
                "and disables TLS verification upstream. Re-run with --allow-insecure-external-tls "
                "to opt in explicitly."
            )
        env["GLKVM_HOST"] = args.host
        env["GLKVM_USER"] = args.user
        env["GLKVM_PASSWORD"] = password
        env["GLKVM_KEYBOARD_LAYOUT"] = "us"
        repo_dir = EXTERNAL_ROOT / "glassontin-glkvm-mcp"
        exe = repo_dir / ".venv" / "bin" / "python"
        os.chdir(repo_dir)
        os.execvpe(str(exe), [str(exe), "-m", "glkvm_mcp.server"], env)

    if args.arm == "kvm-pilot":
        if not has_ca and not args.allow_insecure_external_tls:
            raise SystemExit(
                "ERROR: Upstream `kvm-pilot` defaults to verify_ssl=False when no CA bundle is provided. "
                "Pass --ca-file <path> or opt in explicitly with --allow-insecure-external-tls."
            )
        env["KVM_PILOT_HOST"] = args.host
        env["KVM_PILOT_USER"] = args.user
        env["KVM_PILOT_PASSWD"] = password
        env["KVM_PILOT_DRIVER"] = "glkvm"
        if has_ca and ca_path is not None:
            env["KVM_PILOT_SSL_CA_FILE"] = str(ca_path)
        if args.allow_hid:
            env["KVM_PILOT_MCP_ALLOW_HID"] = "1"
            env["KVM_PILOT_MCP_ALLOW_CONSENT_OFF"] = "1"
            env.pop("KVM_PILOT_MCP_READ_ONLY", None)
        else:
            env["KVM_PILOT_MCP_READ_ONLY"] = "1"
            env.pop("KVM_PILOT_MCP_ALLOW_HID", None)
        exe = EXTERNAL_ROOT / "kvm-pilot" / ".venv" / "bin" / "kvm-pilot-mcp"
        os.execvpe(str(exe), [str(exe)], env)

    if args.arm == "collider" or args.arm.startswith("collider-"):
        profile = args.arm.split("-", 1)[1] if "-" in args.arm else "full"
        env["COLLIDER_RM10_HOST"] = args.host
        env["COLLIDER_RM10_USER"] = args.user
        env["COLLIDER_RM10_PASSWORD"] = password
        env["COLLIDER_RM10_PROFILE"] = profile
        env["COLLIDER_RM10_READ_ONLY"] = "0" if args.allow_hid else "1"
        if has_ca and ca_path is not None:
            env["COLLIDER_RM10_CA_FILE"] = str(ca_path)
        # Share the authoritative journal path (COLLIDER_RM10_JOURNAL or ~/.local/state default).
        exe = REPO_ROOT / ".venv" / "bin" / "collider-kvm-rm10-mcp"
        os.execvpe(str(exe), [str(exe)], env)

    raise SystemExit(f"Unsupported arm: {args.arm}")


if __name__ == "__main__":
    main()
