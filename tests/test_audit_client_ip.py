"""Audit log ``client_ip`` — model persistence, API plumbing, migration column (task-7).

DB-backed module: requires ``CATALOG_DATABASE_URL`` pointing at a schema that is
already migrated to ``20261207_09`` (adds ``audit_log.client_ip``). Without the
environment variable the whole module skips — that is the CI default, and it is
also why the skip is module-level (explicit) instead of a silent pass.

Run locally against a scratch database, never the production one::

    DB=gcac_migtest_$(date +%s)
    createdb -T template0 -E UTF8 --locale=C.utf8 "$DB"
    psql -d "$DB" -c 'CREATE EXTENSION postgis'
    CATALOG_DATABASE_URL="postgresql+psycopg:///$DB" python3 -m alembic upgrade head
    CATALOG_DATABASE_URL="postgresql+psycopg:///$DB" \\
        python3 -m pytest tests/test_audit_client_ip.py -q
    dropdb "$DB"
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")
pytest.importorskip("authlib")

if not os.environ.get("CATALOG_DATABASE_URL"):
    pytest.skip(
        "CATALOG_DATABASE_URL not set (audit client_ip tests need a migrated DB)",
        allow_module_level=True,
    )

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import Text, delete, inspect, select  # noqa: E402

from db.audit import record_audit  # noqa: E402
from db.models import (  # noqa: E402
    AuditLog,
    CatalogEntry,
    CatalogEntryVersion,
    EntryWorkflow,
    UserSession,
)
from db.session import make_session_factory  # noqa: E402
from web.api_v1 import app  # noqa: E402
from web.auth import ROLE_EDITOR, SESSION_COOKIE  # noqa: E402

ACTOR_PREFIX = "test-client-ip-"
ENTRY_IDS = ("TEST-CLIENT-IP-001", "TEST-CLIENT-IP-002")

ENTRY_TEMPLATE = {
    "name": "client_ip audit probe",
    "category": "テスト",
    "provider": "test-suite",
    "provider_type": "official",
    "official_url": "https://example.test/",
    "document_url": "https://example.test/docs",
    "api_key_required": "unknown",
    "connection_status": "未調査",
    "reason": "test: audit client_ip",
}


def _purge(session) -> None:
    """Remove this module's rows; safe on a shared (scratch) test database."""
    for entry_id in ENTRY_IDS:
        session.execute(delete(EntryWorkflow).where(EntryWorkflow.record_id == entry_id))
        session.execute(
            delete(CatalogEntryVersion).where(CatalogEntryVersion.record_id == entry_id)
        )
        session.execute(delete(AuditLog).where(AuditLog.record_id == entry_id))
        session.execute(delete(CatalogEntry).where(CatalogEntry.id == entry_id))
    session.execute(delete(AuditLog).where(AuditLog.actor.like(f"{ACTOR_PREFIX}%")))
    session.execute(delete(UserSession).where(UserSession.user_sub.like(f"{ACTOR_PREFIX}%")))
    session.commit()


@pytest.fixture(scope="module")
def db():
    factory = make_session_factory()
    session = factory()
    _purge(session)  # leftovers from an aborted earlier run
    yield session
    _purge(session)
    session.close()


@pytest.fixture(scope="module")
def client():
    # Loopback peer: with CATALOG_TRUST_CLOUDFLARE unset the peer address is the
    # audited value; with it set (and a loopback peer) CF-Connecting-IP wins.
    with TestClient(app, follow_redirects=False, client=("127.0.0.1", 45678)) as c:
        yield c


@pytest.fixture(autouse=True)
def _oidc_mode(monkeypatch: pytest.MonkeyPatch):
    """Force OIDC mode so the cookie sessions below are not treated as local."""
    monkeypatch.setenv("ENTRA_TENANT_ID", "test-tenant-0000")
    monkeypatch.setenv("ENTRA_CLIENT_ID", "test-client-0000")
    monkeypatch.setenv("ENTRA_CLIENT_SECRET", "test-secret-not-real")


def _cookie(db, roles: list[str]) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    user_sub = f"{ACTOR_PREFIX}{roles[0].split('.')[-1]}-{time.time_ns()}"
    session = UserSession(
        id=f"{ACTOR_PREFIX}session-{time.time_ns()}",
        user_sub=user_sub,
        display_name="client ip probe",
        roles=roles,
        expires_at=now + timedelta(hours=1),
    )
    db.add(session)
    db.commit()
    return {SESSION_COOKIE: session.id}


def _entry_payload(entry_id: str) -> dict:
    return {"id": entry_id, **ENTRY_TEMPLATE}


# --- model / migration ------------------------------------------------------


def test_audit_log_has_client_ip_column_after_migration(db) -> None:
    """The migration must exist in the DB that the app is running against."""
    columns = {c["name"]: c for c in inspect(db.get_bind()).get_columns("audit_log")}
    assert "client_ip" in columns, "apply `alembic upgrade head` (migration 20261207_09)"
    assert columns["client_ip"]["nullable"] is True
    assert isinstance(columns["client_ip"]["type"], Text)


def test_record_audit_persists_client_ip(db) -> None:
    actor = f"{ACTOR_PREFIX}direct"
    record_audit(
        db,
        actor=actor,
        actor_roles=[],
        action="probe",
        reason="test: direct record_audit",
        client_ip="203.0.113.9",
    )
    db.commit()

    row = db.scalar(select(AuditLog).where(AuditLog.actor == actor).order_by(AuditLog.seq.desc()))
    assert row is not None
    assert row.client_ip == "203.0.113.9"


def test_record_audit_client_ip_defaults_to_none(db) -> None:
    """Existing callers (batch jobs, seed data) keep working unchanged."""
    actor = f"{ACTOR_PREFIX}default"
    record_audit(db, actor=actor, actor_roles=[], action="probe")
    db.commit()

    row = db.scalar(select(AuditLog).where(AuditLog.actor == actor).order_by(AuditLog.seq.desc()))
    assert row is not None
    assert row.client_ip is None


# --- API plumbing -----------------------------------------------------------


def test_api_audit_records_peer_ip(client, db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CATALOG_TRUST_CLOUDFLARE", raising=False)
    editor = _cookie(db, [ROLE_EDITOR])
    entry_id = ENTRY_IDS[0]

    response = client.post(
        "/api/v1/entries", json=_entry_payload(entry_id), cookies=editor
    )
    assert response.status_code == 201, response.text

    row = db.scalar(
        select(AuditLog).where(
            AuditLog.record_id == entry_id, AuditLog.action == "create"
        )
    )
    assert row is not None, "create must be audited"
    assert row.client_ip == "127.0.0.1"


def test_api_audit_honours_cloudflare_header_behind_loopback(
    client, db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CATALOG_TRUST_CLOUDFLARE", "1")
    editor = _cookie(db, [ROLE_EDITOR])
    entry_id = ENTRY_IDS[1]

    response = client.post(
        "/api/v1/entries",
        json=_entry_payload(entry_id),
        cookies=editor,
        headers={"CF-Connecting-IP": "198.51.100.7"},
    )
    assert response.status_code == 201, response.text

    row = db.scalar(
        select(AuditLog).where(
            AuditLog.record_id == entry_id, AuditLog.action == "create"
        )
    )
    assert row is not None
    assert row.client_ip == "198.51.100.7"
