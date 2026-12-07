# Security Policy

## Supported Versions

Collider KVM is currently in `0.1.x` pre-1.0 development. Security fixes are applied to the `main` branch.

## Reporting a Vulnerability

If you discover a security vulnerability in Collider KVM—especially involving hardware KVM authentication, TLS verification, credential handling, HID safety policy enforcement, or crash-recovery journaling—please **do not** open a public GitHub issue.

Instead, please report it privately using **GitHub Security Advisories** ("Report a vulnerability" under the repository's **Security** tab).

Please include:
- A clear description of the vulnerability and affected file(s) / component(s).
- Steps to reproduce or a minimal proof of concept.
- Potential impact (e.g., credential disclosure, policy bypass, unintended physical HID input).

We aim to acknowledge reports within 72 hours and provide a fix or mitigation plan as quickly as possible.

## Security Design Expectations

- **TLS verification is enabled by default** (`verify_tls=True`) and cannot be disabled via environment variables.
- **Session tokens are transmitted in HTTP headers** (never in query strings by default) and redacted from error messages and SQLite journal entries.
- **Credentials should never be stored in source control or command-line arguments**; use OS keychains (e.g. macOS Keychain) or secret managers to inject `COLLIDER_RM10_PASSWORD` at runtime.
- **Use `COLLIDER_RM10_READ_ONLY=1`** when only screen observation is needed, and `COLLIDER_RM10_BLOCKED_KEYS=F10` (or `COLLIDER_RM10_SAFE_BIOS=1`) to block specific dangerous keys on bare-metal BIOS/UEFI targets.
