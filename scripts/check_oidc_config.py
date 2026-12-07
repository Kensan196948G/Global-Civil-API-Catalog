"""Read-only readiness check for Entra ID OIDC configuration.

The catalog supports two authentication modes (``web/auth.py::auth_mode``):

* ``local`` — username/password stored in ``local_users`` (current production)
* ``oidc``  — Microsoft Entra ID Authorization Code + PKCE

This script answers one operational question without touching the network or
printing secrets: *is the OIDC configuration complete and internally
consistent, or is the deployment still deliberately in local mode?* It is
meant to run before a production cutover and from the release checklist.

Usage:
    python scripts/check_oidc_config.py [--json] [--allow-local]

Exit codes:
    0  OIDC is fully configured, or local mode was explicitly allowed
    1  a misconfiguration was found (partial OIDC, invalid ids, insecure URL)
    2  local mode is active and --allow-local was not given

The secret value is never emitted; only its presence/length class is reported.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any
from urllib.parse import urlparse

GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
SECRET_MIN_LENGTH = 10
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

OK = "ok"
WARN = "warn"
ERROR = "error"


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def _auth_mode(env: dict[str, str]) -> str:
    explicit = env.get("CATALOG_AUTH_MODE", "").strip().lower()
    if explicit in ("local", "oidc"):
        return explicit
    return "oidc" if env.get("ENTRA_TENANT_ID", "").strip() else "local"


def _base_url_is_secure(base_url: str) -> bool:
    parsed = urlparse(base_url)
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and (parsed.hostname or "") in LOCAL_HOSTS


def evaluate(env: dict[str, str], *, allow_local: bool) -> tuple[int, dict[str, Any]]:
    """Return (exit_code, report). ``env`` is injected for testability."""
    mode = _auth_mode(env)
    checks: list[dict[str, str]] = []

    explicit = env.get("CATALOG_AUTH_MODE", "").strip().lower()
    if explicit and explicit not in ("local", "oidc"):
        checks.append(
            _check(
                "auth_mode",
                ERROR,
                f"CATALOG_AUTH_MODE='{explicit}' is not one of local|oidc",
            )
        )
        return 1, {"mode": mode, "checks": checks}

    base_url = env.get("CATALOG_BASE_URL", "").strip()
    if not base_url:
        checks.append(
            _check(
                "base_url",
                WARN,
                "CATALOG_BASE_URL is unset; redirect URI falls back to http://localhost:49232",
            )
        )
    elif not _base_url_is_secure(base_url):
        checks.append(
            _check(
                "base_url",
                ERROR,
                "CATALOG_BASE_URL must be https outside localhost "
                f"(got scheme={urlparse(base_url).scheme!r})",
            )
        )
    else:
        checks.append(_check("base_url", OK, "redirect base URL uses a secure scheme"))

    if mode == "local":
        checks.append(
            _check(
                "mode",
                WARN if allow_local else ERROR,
                "local username/password mode is active (Entra ID OIDC is not configured)",
            )
        )
        if allow_local:
            checks.append(_check("local_decision", OK, "local mode explicitly allowed"))
            return 0, {"mode": mode, "checks": checks}
        return 2, {"mode": mode, "checks": checks}

    # --- OIDC mode ---------------------------------------------------------
    checks.append(_check("mode", OK, "oidc (Entra ID) is active"))

    tenant = env.get("ENTRA_TENANT_ID", "").strip()
    client = env.get("ENTRA_CLIENT_ID", "").strip()
    secret = env.get("ENTRA_CLIENT_SECRET", "")
    for name, value in (("ENTRA_TENANT_ID", tenant), ("ENTRA_CLIENT_ID", client)):
        if not value:
            checks.append(_check(name, ERROR, "required in oidc mode but unset"))
        elif not GUID_RE.match(value):
            checks.append(_check(name, ERROR, "must be a GUID (xxxxxxxx-xxxx-...)"))
        else:
            checks.append(_check(name, OK, "valid GUID shape"))

    if not secret:
        checks.append(_check("ENTRA_CLIENT_SECRET", ERROR, "required in oidc mode but unset"))
    elif len(secret) < SECRET_MIN_LENGTH:
        checks.append(_check("ENTRA_CLIENT_SECRET", ERROR, "value is implausibly short"))
    else:
        checks.append(_check("ENTRA_CLIENT_SECRET", OK, "present (value not printed)"))

    if base_url:
        redirect = f"{base_url.rstrip('/')}/auth/callback"
        checks.append(_check("redirect_uri", OK, f"expected redirect URI: {redirect}"))
    else:
        checks.append(
            _check("redirect_uri", WARN, "set CATALOG_BASE_URL before registering the redirect URI")
        )

    failed = [item for item in checks if item["status"] == ERROR]
    return (1 if failed else 0), {"mode": mode, "checks": checks}


def _print_human(report: dict[str, Any]) -> None:
    icons = {OK: "OK  ", WARN: "WARN", ERROR: "ERROR"}
    for item in report["checks"]:
        print(f"[{icons[item['status']]}] {item['name']}: {item['detail']}")
    print(f"OIDC_MODE={report['mode']}")


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Entra ID OIDC readiness check.")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument(
        "--allow-local",
        action="store_true",
        help="treat local username/password mode as an accepted decision (exit 0)",
    )
    args = parser.parse_args(argv)
    source = dict(os.environ if env is None else env)
    code, report = evaluate(source, allow_local=args.allow_local)
    if args.json:
        print(json.dumps({"exit_code": code, **report}, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return code


if __name__ == "__main__":
    sys.exit(main())
