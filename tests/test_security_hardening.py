"""Security-hardening regression tests (task-4).

Covers three invariants that previously had no test:

1. The client IP used for rate limiting/auditing is never taken from
   ``X-Forwarded-For`` (client-controlled), and Cloudflare's
   ``CF-Connecting-IP`` is honoured only behind an opt-in flag from a
   loopback tunnel peer.
2. The UI server binds loopback by default and its systemd unit does too; the
   API unit disables uvicorn's own X-Forwarded-For rewrite.
3. The tracked-file secret scanner detects the credential shapes it claims to
   and stays quiet on the patterns this repository legitimately contains.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from starlette.requests import Request

from scripts.scan_secrets import scan, scan_text
from web import api_v1
from web.ratelimit import RateLimiter
from web.server import (
    drop_untrusted_client_ip_header,
    is_loopback_address,
    parse_args,
)

ROOT = Path(__file__).resolve().parents[1]


def _request(peer: str | None, headers: dict[str, str] | None = None) -> Request:
    """Build a minimal ASGI scope so `request.client` / headers are controlled."""
    raw_headers = [
        (name.lower().encode("latin-1"), value.encode("latin-1"))
        for name, value in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/auth/login",
        "raw_path": b"/auth/login",
        "query_string": b"",
        "headers": raw_headers,
        "client": (peer, 12345) if peer is not None else None,
        "server": ("127.0.0.1", 49232),
    }
    return Request(scope)


def _login(peer: str, headers: dict[str, str]) -> JSONResponse:
    """Drive the real login rate-limit middleware with a stub downstream."""

    async def call_next(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    return asyncio.run(api_v1.rate_limit_middleware(_request(peer, headers), call_next))


# --- 1. client IP trust boundary -------------------------------------------


@pytest.mark.parametrize("spoof", ["198.51.100.1", "10.0.0.1, 198.51.100.2", "127.0.0.1", "junk"])
def test_x_forwarded_for_never_changes_client_ip(
    monkeypatch: pytest.MonkeyPatch, spoof: str
) -> None:
    monkeypatch.delenv("CATALOG_TRUST_CLOUDFLARE", raising=False)
    peer = "203.0.113.10"

    assert api_v1._client_ip(_request(peer, {"x-forwarded-for": spoof})) == peer


@pytest.mark.parametrize("flag", ["", "0", "no", "off", "disabled"])
def test_cloudflare_header_ignored_without_opt_in(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("CATALOG_TRUST_CLOUDFLARE", flag)

    request = _request("127.0.0.1", {"cf-connecting-ip": "198.51.100.7"})

    assert api_v1._client_ip(request) == "127.0.0.1"


def test_cloudflare_header_ignored_for_non_loopback_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CATALOG_TRUST_CLOUDFLARE", "1")
    request = _request("203.0.113.10", {"cf-connecting-ip": "198.51.100.7"})

    assert api_v1._client_ip(request) == "203.0.113.10"


def test_cloudflare_header_used_for_loopback_peer_with_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CATALOG_TRUST_CLOUDFLARE", "1")
    request = _request("127.0.0.1", {"cf-connecting-ip": "198.51.100.7"})

    assert api_v1._client_ip(request) == "198.51.100.7"


@pytest.mark.parametrize(
    "value",
    ["not-an-ip", "198.51.100.7:443", "198.51.100.7, 203.0.113.9", "127.0.0.1/32", ""],
)
def test_malformed_cloudflare_value_fails_closed_to_peer(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CATALOG_TRUST_CLOUDFLARE", "1")
    request = _request("127.0.0.1", {"cf-connecting-ip": value})

    assert api_v1._client_ip(request) == "127.0.0.1"


def test_ipv6_client_ip_is_canonicalized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_TRUST_CLOUDFLARE", "1")
    request = _request("127.0.0.1", {"cf-connecting-ip": "2001:0DB8:0:0::1"})

    # Canonical form keeps the rate-limit key stable across spellings.
    assert api_v1._client_ip(request) == "2001:db8::1"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("127.0.0.1", True),
        ("127.10.20.30", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("128.0.0.1", False),
        ("0.0.0.0", False),
        ("not-an-ip", False),
        ("", False),
    ],
)
def test_is_loopback_address(value: str, expected: bool) -> None:
    assert is_loopback_address(value) is expected


def test_login_rate_limit_key_ignores_rotating_xff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The regression that motivated task-4: rotating XFF minted fresh buckets."""
    monkeypatch.delenv("CATALOG_TRUST_CLOUDFLARE", raising=False)
    monkeypatch.setattr(api_v1, "login_limiter", RateLimiter(limit=1, window_seconds=300))
    peer = "203.0.113.10"

    first = _login(peer, {"x-forwarded-for": "198.51.100.1"})
    second = _login(peer, {"x-forwarded-for": "198.51.100.2"})

    assert first.status_code == 200
    assert second.status_code == 429


def test_cloudflare_ip_partitions_login_buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_TRUST_CLOUDFLARE", "1")
    monkeypatch.setattr(api_v1, "login_limiter", RateLimiter(limit=1, window_seconds=300))
    peer = "127.0.0.1"

    first = _login(peer, {"cf-connecting-ip": "198.51.100.1"})
    other_client = _login(peer, {"cf-connecting-ip": "198.51.100.2"})
    first_again = _login(peer, {"cf-connecting-ip": "198.51.100.1"})

    assert first.status_code == 200
    assert other_client.status_code == 200
    assert first_again.status_code == 429


def test_cloudflare_ip_ignored_for_login_without_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CATALOG_TRUST_CLOUDFLARE", raising=False)
    monkeypatch.setattr(api_v1, "login_limiter", RateLimiter(limit=1, window_seconds=300))

    first = _login("127.0.0.1", {"cf-connecting-ip": "198.51.100.1"})
    second = _login("127.0.0.1", {"cf-connecting-ip": "198.51.100.2"})

    assert first.status_code == 200
    assert second.status_code == 429


def test_ui_proxy_drops_client_ip_header_from_remote_peer() -> None:
    headers = {"CF-Connecting-IP": "198.51.100.7", "Authorization": "Bearer test"}

    cleaned = drop_untrusted_client_ip_header(headers, "203.0.113.10")

    assert all(key.lower() != "cf-connecting-ip" for key in cleaned)
    assert cleaned["Authorization"] == "Bearer test"


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_ui_proxy_keeps_client_ip_header_from_loopback_peer(peer: str) -> None:
    headers = {"cf-connecting-ip": "198.51.100.7"}

    assert drop_untrusted_client_ip_header(headers, peer) == headers


# --- 2. bind + unit invariants ---------------------------------------------


def test_parse_args_default_host_is_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CATALOG_HOST", raising=False)

    assert parse_args([]).host == "127.0.0.1"


def test_parse_args_host_still_overridable_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_HOST", "192.0.2.10")

    assert parse_args([]).host == "192.0.2.10"


def test_web_unit_binds_loopback_only() -> None:
    unit = (ROOT / "deploy" / "global-civil-api-catalog-web.service").read_text(encoding="utf-8")

    assert "--host 127.0.0.1" in unit
    assert "0.0.0.0" not in unit


def test_api_unit_disables_uvicorn_proxy_header_rewrite() -> None:
    """uvicorn rewrites request.client from XFF; the app must own that decision.

    See uvicorn 0.38 ``ProxyHeadersMiddleware`` / ``_TrustedHosts`` — with the
    default ``trusted_hosts=127.0.0.1`` a loopback peer (our UI proxy) causes
    ``request.client.host`` to become the first untrusted X-Forwarded-For
    entry, i.e. an attacker-controlled value.
    """
    unit = (ROOT / "deploy" / "global-civil-api-catalog-api.service").read_text(encoding="utf-8")

    assert "--no-proxy-headers" in unit
    assert "--host 127.0.0.1" in unit


# --- 3. secret scanner ------------------------------------------------------

_FAKE_AWS_KEY = "AKIA" + "Q" * 16
_FAKE_GITHUB_TOKEN = "ghp" + "_" + "a" * 36
_FAKE_PRIVATE_KEY = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
_FAKE_DB_URL = "postgresql://app:" + "hunter2hunter2" + "@db.example:5432/app"


def test_scanner_detects_high_confidence_credentials() -> None:
    text = "\n".join(
        [
            f'aws_access_key_id = "{_FAKE_AWS_KEY}"',
            f'token = "{_FAKE_GITHUB_TOKEN}"',
            _FAKE_PRIVATE_KEY,
            f'url = "{_FAKE_DB_URL}"',
        ]
    )

    rule_ids = {finding.rule_id for finding in scan_text(text, "app/settings.py")}

    assert rule_ids == {"aws-access-key-id", "github-token", "private-key", "db-url-password"}


def test_scanner_masks_detected_values() -> None:
    findings = scan_text(f'key = "{_FAKE_AWS_KEY}"', "app/settings.py")

    assert len(findings) == 1
    # Never print a usable credential, but keep enough to locate it.
    assert _FAKE_AWS_KEY not in findings[0].format()
    assert "len=" in findings[0].masked


def test_scanner_ignores_clean_text() -> None:
    assert scan_text("def add(a: int, b: int) -> int:\n    return a + b\n", "web/app.py") == []


def test_scanner_honours_inline_allowlist() -> None:
    line = f'fixture = "{_FAKE_AWS_KEY}"  # secret-scan: allow'

    assert scan_text(line, "tests/fixture.py") == []


def test_scanner_skips_placeholder_db_urls_in_ci_and_tests() -> None:
    line = f'CATALOG_DATABASE_URL="{_FAKE_DB_URL}"'

    assert scan_text(line, ".github/workflows/validate.yml") == []
    assert scan_text(line, "tests/test_db.py") == []
    # ...but the same password outside those paths is a finding.
    assert scan_text(line, "deploy/service.env")[0].rule_id == "db-url-password"


def test_scanner_walks_tree_without_git(tmp_path: Path) -> None:
    """CI always has git, but the fallback must not silently scan nothing."""
    (tmp_path / "clean.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "leak.py").write_text(f'key = "{_FAKE_AWS_KEY}"\n', encoding="utf-8")

    findings, scanned = scan(tmp_path)

    assert scanned == 2
    assert [finding.rule_id for finding in findings] == ["aws-access-key-id"]
    assert findings[0].path == "leak.py"


def test_scanner_repository_is_clean() -> None:
    """The gate must be at zero before CI is allowed to enforce it."""
    findings, scanned = scan(ROOT)

    assert scanned > 100
    assert [finding.format() for finding in findings] == []
