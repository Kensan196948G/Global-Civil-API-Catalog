"""Client-IP trust boundary for the API layer (stdlib only).

The UI is exposed only through Cloudflare Tunnel, so the API's TCP peer is the
local reverse proxy rather than the end user. Two headers could carry the real
client address, and they are not equally trustworthy:

* ``X-Forwarded-For`` is client-controlled: the UI proxy appends the TCP peer
  (the tunnel) to whatever the browser already sent, so its value can be
  forged. It is never used.
* ``CF-Connecting-IP`` is written by Cloudflare's edge on tunnel traffic, but
  the API cannot tell tunnel traffic apart from a direct connection. It is
  therefore honoured only when ``CATALOG_TRUST_CLOUDFLARE`` is enabled *and*
  the immediate peer is loopback.

Anything malformed falls back to the peer address (fail closed), so a forged
header can never mint a fresh rate-limit bucket. This module has no third-party
imports so the trust matrix can be tested without the API's ``db`` extras.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Mapping

TRUST_CLOUDFLARE_ENV = "CATALOG_TRUST_CLOUDFLARE"
CF_CONNECTING_IP_HEADER = "cf-connecting-ip"
_TRUST_FLAG_VALUES = {"1", "true", "yes", "on"}
UNKNOWN_CLIENT_IP = "unknown"


def trust_cloudflare_headers() -> bool:
    """True when the operator opted in to Cloudflare's client-IP header."""
    return os.environ.get(TRUST_CLOUDFLARE_ENV, "").strip().lower() in _TRUST_FLAG_VALUES


def normalize_ip(value: str) -> str | None:
    """Return a canonical IP literal, or None when ``value`` is not one.

    Rejects ports, CIDR ranges, comma-separated lists and other header
    smuggling shapes, so the result is safe to use as a rate-limit key.
    """
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address)


def is_loopback_ip(value: str) -> bool:
    """True when ``value`` is a loopback address literal (127/8, ::1)."""
    normalized = normalize_ip(value)
    return normalized is not None and ipaddress.ip_address(normalized).is_loopback


def _header(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup that also works with a plain dict."""
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return ""


def resolve_client_ip(peer_host: str | None, headers: Mapping[str, str]) -> str:
    """Resolve the security-relevant client IP for rate limiting and auditing.

    ``peer_host`` is the immediate TCP peer as reported by the server; it must
    never be derived from a request header. See the module docstring for why
    ``X-Forwarded-For`` is ignored entirely.
    """
    peer = peer_host.strip() if peer_host and peer_host.strip() else UNKNOWN_CLIENT_IP
    if not trust_cloudflare_headers() or not is_loopback_ip(peer):
        return peer
    return normalize_ip(_header(headers, CF_CONNECTING_IP_HEADER)) or peer
