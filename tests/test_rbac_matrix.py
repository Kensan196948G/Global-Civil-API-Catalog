"""RBAC matrix: every role × every endpoint in ``docs/rbac-role-matrix.md``.

Prerequisites are the same as ``tests/test_auth_rbac.py``: the optional
``db`` extras (SQLAlchemy/FastAPI/authlib) and a real PostgreSQL via
``CATALOG_DATABASE_URL``. Without them the whole module skips with an
explicit reason (CI has no database); local verification against the demo
PostgreSQL is the required evidence before merge.

The expected codes come from the matrix in ``docs/rbac-role-matrix.md`` §3.
The 401/403 split was audited empirically for this module:

* no session / expired session / revoked session -> 401;
* authenticated session whose roles do not intersect the endpoint's allowed
  roles -> 403 (``web.auth.require_role``).

The matrix previously documented 401 for a *logged-in Viewer* on staff-only
endpoints (transitions, versions, audit, tasks); that contradicted
``require_role`` and the tests below pin the actual 403. The document was
corrected alongside these tests.

Every assertion message names role × method × path and the expected code, so
a broken matrix cell is identifiable without reading the test body.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")
pytest.importorskip("authlib")

if not os.environ.get("CATALOG_DATABASE_URL"):
    pytest.skip(
        "CATALOG_DATABASE_URL not set (RBAC matrix needs a real PostgreSQL; "
        "same prerequisites as tests/test_auth_rbac.py)",
        allow_module_level=True,
    )

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, or_, select  # noqa: E402

import web.api_v1  # noqa: E402
from db.models import (  # noqa: E402
    AuditLog,
    CatalogEntry,
    CatalogEntryVersion,
    EntryWorkflow,
    LocalUser,
    UserSession,
    WebhookSubscription,
)
from db.session import make_session_factory  # noqa: E402
from web.api_v1 import app  # noqa: E402
from web.auth import (  # noqa: E402
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_EDITOR,
    ROLE_VERIFIER,
    ROLE_VIEWER,
    SESSION_COOKIE,
    hash_password,
)
from web.ratelimit import RateLimiter  # noqa: E402

# Uppercase prefix for catalog ids (EntryCreate pattern is ^[A-Z0-9][A-Z0-9-]*$);
# lowercase prefix for local usernames (login normalises to lowercase).
PREFIX = "RBACMX-"
USER_PREFIX = "rbacmx-"
TEST_PASSWORD = "RbacMatrixPassw0rd!2026"

ROLE_BY_IDENTITY = {
    "viewer": ROLE_VIEWER,
    "editor": ROLE_EDITOR,
    "verifier": ROLE_VERIFIER,
    "approver": ROLE_APPROVER,
    "admin": ROLE_ADMIN,
}
IDENTITIES = ("anonymous", *ROLE_BY_IDENTITY)


# --- fixtures --------------------------------------------------------------


@pytest.fixture(autouse=True)
def deterministic_auth_env(monkeypatch: pytest.MonkeyPatch):
    """Local auth mode, no demo bypass, unlimited rate limits.

    The bypass must be off or every anonymous request would be served as the
    synthetic Viewer session (``CATALOG_AUTH_BYPASS`` is set by the demo stack
    launcher). Rate limits are raised because the matrix intentionally issues
    many writes from a few sessions.
    """
    monkeypatch.delenv("CATALOG_AUTH_BYPASS", raising=False)
    monkeypatch.delenv("ENTRA_TENANT_ID", raising=False)
    monkeypatch.setenv("CATALOG_AUTH_MODE", "local")
    monkeypatch.setattr(web.api_v1, "write_limiter", RateLimiter(limit=10**6, window_seconds=1))
    monkeypatch.setattr(web.api_v1, "login_limiter", RateLimiter(limit=10**6, window_seconds=1))


@pytest.fixture(scope="module")
def matrix_db():
    factory = make_session_factory()
    session = factory()
    yield session
    _cleanup(session)
    session.close()


@pytest.fixture(scope="module")
def matrix_client():
    with TestClient(app, follow_redirects=False) as client:
        yield client


@pytest.fixture(scope="module")
def matrix_sessions(matrix_db):
    """One long-lived session per staff/member role (non-local subs: no recheck)."""
    sessions: dict[str, str] = {}
    for identity, role in ROLE_BY_IDENTITY.items():
        session = UserSession(
            id=f"{PREFIX}sess-{identity}-{uuid.uuid4().hex[:8]}",
            user_sub=f"{PREFIX}sub-{identity}-{uuid.uuid4().hex[:8]}",
            display_name=f"RBAC matrix {identity}",
            roles=[role],
            expires_at=_now() + timedelta(hours=3),
        )
        matrix_db.add(session)
        sessions[identity] = session.id
    matrix_db.commit()
    yield sessions


@pytest.fixture(scope="module")
def entry_factory(matrix_db):
    def make(*, state: str = "draft", with_version: bool = False) -> str:
        entry_id = _unique_id("ENTRY")
        matrix_db.add(
            CatalogEntry(
                id=entry_id,
                name=f"RBAC matrix fixture {entry_id}",
                category="テスト",
                provider=PREFIX,
                provider_type="official",
                official_url="https://example.test/rbac",
                document_url="https://example.test/rbac/docs",
                api_key_required="unknown",
                connection_status="未調査",
            )
        )
        matrix_db.add(EntryWorkflow(record_id=entry_id, state=state))
        if with_version:
            matrix_db.add(
                CatalogEntryVersion(
                    record_id=entry_id,
                    version=1,
                    snapshot={"name": f"RBAC matrix snapshot {entry_id}"},
                    created_by="rbac-matrix",
                )
            )
        matrix_db.commit()
        return entry_id

    return make


@pytest.fixture(scope="module")
def webhook_factory(matrix_db):
    def make() -> str:
        webhook_id = f"wh_rbacmx-{uuid.uuid4().hex[:8]}"
        matrix_db.add(
            WebhookSubscription(
                id=webhook_id,
                name=f"RBAC matrix webhook {webhook_id}",
                url="http://127.0.0.1:9/rbac-matrix",  # closed port: fast, local-only
                events=["entry.created"],
                secret="rbac-matrix-secret",  # fictional test secret
                is_active=True,
                created_by="rbac-matrix",
            )
        )
        matrix_db.commit()
        return webhook_id

    return make


@pytest.fixture(scope="module")
def local_user_factory(matrix_db):
    def make(role: str, *, prefix: str = "user") -> str:
        username = f"{USER_PREFIX}{prefix}-{uuid.uuid4().hex[:8]}"
        matrix_db.add(
            LocalUser(
                username=username,
                password_hash=hash_password(TEST_PASSWORD),
                display_name=f"RBAC matrix {prefix}",
                role=role,
                is_active=True,
            )
        )
        matrix_db.commit()
        return username

    return make


# --- helpers ---------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _unique_id(tag: str) -> str:
    return f"{PREFIX}{tag}-{uuid.uuid4().hex[:10].upper()}"


def _cleanup(db) -> None:
    """Remove every row this module created (children before parents)."""
    entry_ids = list(
        db.scalars(
            select(CatalogEntry.id).where(
                or_(
                    CatalogEntry.id.like(f"{PREFIX}%"),
                    CatalogEntry.provider.like(f"{PREFIX}%"),
                )
            )
        )
    )
    if entry_ids:
        db.execute(delete(EntryWorkflow).where(EntryWorkflow.record_id.in_(entry_ids)))
        db.execute(
            delete(CatalogEntryVersion).where(CatalogEntryVersion.record_id.in_(entry_ids))
        )
        db.execute(delete(AuditLog).where(AuditLog.record_id.in_(entry_ids)))
        db.execute(delete(CatalogEntry).where(CatalogEntry.id.in_(entry_ids)))
    db.execute(delete(AuditLog).where(AuditLog.actor.like(f"{PREFIX}%")))
    db.execute(delete(AuditLog).where(AuditLog.actor.like(f"local:{USER_PREFIX}%")))
    db.execute(delete(AuditLog).where(AuditLog.record_id.like(f"local:{USER_PREFIX}%")))
    db.execute(delete(UserSession).where(UserSession.user_sub.like(f"{PREFIX}%")))
    db.execute(delete(UserSession).where(UserSession.user_sub.like(f"local:{USER_PREFIX}%")))
    db.execute(delete(LocalUser).where(LocalUser.username.like(f"{USER_PREFIX}%")))
    db.execute(delete(WebhookSubscription).where(WebhookSubscription.id.like("wh_rbacmx-%")))
    db.commit()


def _make_session(
    db,
    role: str,
    *,
    user_sub: str | None = None,
    expired: bool = False,
    last_role_check_at: datetime | None = None,
) -> str:
    session = UserSession(
        id=f"{PREFIX}sess-{uuid.uuid4().hex}",
        user_sub=user_sub or f"{PREFIX}sub-{uuid.uuid4().hex}",
        display_name="RBAC matrix special session",
        roles=[role],
        expires_at=_now() + (timedelta(hours=-1) if expired else timedelta(hours=2)),
    )
    if last_role_check_at is not None:
        session.last_role_check_at = last_role_check_at
    db.add(session)
    db.commit()
    return session.id


def _call(client, sessions, identity: str, method: str, path: str, **kwargs):
    cookies = {} if identity == "anonymous" else {SESSION_COOKIE: sessions[identity]}
    return client.request(method, path, cookies=cookies, **kwargs)


def _assert_status(response, identity: str, method: str, path: str, expected: int) -> None:
    assert response.status_code == expected, (
        f"RBAC matrix violation: role={identity} {method} {path} -> "
        f"{response.status_code}, expected {expected} (docs/rbac-role-matrix.md); "
        f"body={response.text[:300]}"
    )


def _params(mapping: dict[str, int]):
    return [
        pytest.param(identity, expected, id=identity)
        for identity, expected in mapping.items()
    ]


def _entry_body(entry_id: str) -> dict:
    return {
        "id": entry_id,
        "name": f"RBAC matrix entry {entry_id}",
        "category": "テスト",
        "provider": PREFIX,
        "provider_type": "official",
        "official_url": "https://example.test/rbac",
        "document_url": "https://example.test/rbac/docs",
        "api_key_required": "unknown",
        "connection_status": "未調査",
        "reason": "RBAC matrix: fictional test entry",
    }


# --- §3.1 public reads -----------------------------------------------------


@pytest.mark.parametrize("identity,expected", _params({i: 200 for i in IDENTITIES}))
def test_entries_list_is_public(matrix_client, matrix_sessions, identity, expected) -> None:
    response = _call(matrix_client, matrix_sessions, identity, "GET", "/api/v1/entries")
    _assert_status(response, identity, "GET", "/api/v1/entries", expected)


@pytest.mark.parametrize("identity,expected", _params({i: 200 for i in IDENTITIES}))
def test_published_entry_detail_is_public(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    entry_id = entry_factory(state="published")
    path = f"/api/v1/entries/{entry_id}"
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 404,
            "viewer": 404,
            "editor": 200,
            "verifier": 200,
            "approver": 200,
            "admin": 200,
        }
    ),
)
def test_draft_entry_detail_visibility(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    # Non-published entries are hidden from anonymous/viewer sessions (404, not
    # 403: their existence must not leak) and visible to every staff role.
    entry_id = entry_factory(state="draft")
    path = f"/api/v1/entries/{entry_id}"
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/verifications",
        "/api/v1/metadata",
        "/api/v1/health",
        "/api/v1/entries/stewardship-gaps",
    ],
)
@pytest.mark.parametrize("identity,expected", _params({i: 200 for i in IDENTITIES}))
def test_public_metadata_endpoints(
    matrix_client, matrix_sessions, identity, expected, path
) -> None:
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)


# --- §3.2 writes (require_editor) ------------------------------------------


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 401,
            "viewer": 403,
            "editor": 201,
            "verifier": 403,
            "approver": 403,
            "admin": 201,
        }
    ),
)
def test_create_entry_matrix(matrix_client, matrix_sessions, identity, expected) -> None:
    entry_id = _unique_id("CREATE")
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "POST",
        "/api/v1/entries",
        json=_entry_body(entry_id),
    )
    _assert_status(response, identity, "POST", "/api/v1/entries", expected)
    if expected == 201:
        assert response.json()["id"] == entry_id
        assert response.json()["workflow_state"] == "draft"


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 401,
            "viewer": 403,
            "editor": 200,
            "verifier": 403,
            "approver": 403,
            "admin": 200,
        }
    ),
)
def test_patch_entry_matrix(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    entry_id = entry_factory(state="draft")
    path = f"/api/v1/entries/{entry_id}"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "PATCH",
        path,
        json={"connection_status": "利用終了", "reason": f"RBAC matrix: patch as {identity}"},
    )
    _assert_status(response, identity, "PATCH", path, expected)


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 401,
            "viewer": 403,
            "editor": 200,
            "verifier": 403,
            "approver": 403,
            "admin": 200,
        }
    ),
)
def test_try_it_matrix(
    matrix_client, matrix_sessions, identity, expected, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.test/rbac/data.json"
    monkeypatch.setattr(web.api_v1, "validate_public_url", lambda *a, **k: None)
    monkeypatch.setattr(web.api_v1, "fetch_public_url", lambda *a, **k: (200, b'{"ok": true}', url))
    path = "/api/v1/try-it"
    response = _call(
        matrix_client, matrix_sessions, identity, "POST", path, json={"url": url}
    )
    _assert_status(response, identity, "POST", path, expected)


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 401,
            "viewer": 403,
            "editor": 201,
            "verifier": 403,
            "approver": 403,
            "admin": 201,
        }
    ),
)
def test_import_openapi_matrix(matrix_client, matrix_sessions, identity, expected) -> None:
    title = f"{PREFIX}OPENAPI-{uuid.uuid4().hex[:6].upper()}"
    spec = {
        "openapi": "3.0.0",
        "info": {"title": title, "version": "1.0.0"},
        "servers": [{"url": f"https://example.test/rbac-{uuid.uuid4().hex[:6]}"}],
        "paths": {"/items": {"get": {"summary": "List items"}}},
    }
    path = "/api/v1/import/openapi"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "POST",
        path,
        json={"name": title, "spec": spec, "reason": f"RBAC matrix: import as {identity}"},
    )
    _assert_status(response, identity, "POST", path, expected)
    if expected == 201:
        assert response.json()["created"], response.text()


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 401,
            "viewer": 403,
            "editor": 200,
            "verifier": 403,
            "approver": 403,
            "admin": 200,
        }
    ),
)
def test_lifecycle_transition_matrix(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    # epic #48 lifecycle change is a separate write from the approval workflow
    # and is guarded by require_editor (Editor/Admin).
    entry_id = entry_factory(state="draft")
    path = f"/api/v1/entries/{entry_id}/lifecycle"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "POST",
        path,
        json={
            "lifecycle_status": "deprecated",
            "reason": f"RBAC matrix: lifecycle as {identity}",
        },
    )
    _assert_status(response, identity, "POST", path, expected)
    if expected == 200:
        assert response.json()["lifecycle_status"] == "deprecated"


# --- §3.3 delete / restore (Admin only) ------------------------------------


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 401,
            "viewer": 403,
            "editor": 403,
            "verifier": 403,
            "approver": 403,
            "admin": 204,
        }
    ),
)
def test_delete_entry_matrix(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    entry_id = entry_factory(state="draft")
    path = f"/api/v1/entries/{entry_id}"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "DELETE",
        path,
        params={"reason": f"RBAC matrix: delete as {identity}"},
    )
    _assert_status(response, identity, "DELETE", path, expected)
    if expected == 204:
        detail = _call(matrix_client, matrix_sessions, "admin", "GET", path)
        assert detail.status_code == 404, "logically deleted entry must be hidden from reads"


@pytest.mark.parametrize(
    "identity,expected",
    _params(
        {
            "anonymous": 401,
            "viewer": 403,
            "editor": 403,
            "verifier": 403,
            "approver": 403,
            "admin": 200,
        }
    ),
)
def test_restore_entry_matrix(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    entry_id = entry_factory(state="draft", with_version=True)
    path = f"/api/v1/entries/{entry_id}/restore"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "POST",
        path,
        json={"version": 1, "reason": f"RBAC matrix: restore as {identity}"},
    )
    _assert_status(response, identity, "POST", path, expected)


# --- §3.4 workflow transitions (require_staff + per-action roles) ----------

TRANSITION_FROM = {
    "submit": "draft",
    "review_ok": "in_review",
    "approve": "pending_approval",
    "send_back": "in_review",
    "reopen": "published",
}
TRANSITION_TO = {
    "submit": "in_review",
    "review_ok": "pending_approval",
    "approve": "published",
    "send_back": "draft",
    "reopen": "draft",
}
TRANSITION_MATRIX: dict[str, dict[str, int]] = {
    "submit": {
        "anonymous": 401,
        "viewer": 403,
        "editor": 200,
        "verifier": 403,
        "approver": 403,
        "admin": 200,
    },
    "review_ok": {
        "anonymous": 401,
        "viewer": 403,
        "editor": 403,
        "verifier": 200,
        "approver": 403,
        "admin": 200,
    },
    "approve": {
        "anonymous": 401,
        "viewer": 403,
        "editor": 403,
        "verifier": 403,
        "approver": 200,
        "admin": 200,
    },
    "send_back": {
        "anonymous": 401,
        "viewer": 403,
        "editor": 403,
        "verifier": 200,
        "approver": 200,
        "admin": 200,
    },
    "reopen": {
        "anonymous": 401,
        "viewer": 403,
        "editor": 200,
        "verifier": 403,
        "approver": 403,
        "admin": 200,
    },
}
TRANSITION_CASES = [
    pytest.param(action, identity, expected, id=f"{action}-{identity}")
    for action, expected_by_identity in TRANSITION_MATRIX.items()
    for identity, expected in expected_by_identity.items()
]


@pytest.mark.parametrize("action,identity,expected", TRANSITION_CASES)
def test_transition_matrix(
    matrix_client, matrix_sessions, entry_factory, action, identity, expected
) -> None:
    entry_id = entry_factory(state=TRANSITION_FROM[action])
    path = f"/api/v1/entries/{entry_id}/transitions"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "POST",
        path,
        json={"action": action, "reason": f"RBAC matrix: {action} as {identity}"},
    )
    _assert_status(response, identity, "POST", path, expected)
    if expected == 200:
        assert response.json()["state"] == TRANSITION_TO[action]


# --- §3.5 versions / audit / tasks (require_staff) -------------------------

STAFF_ONLY = {
    "anonymous": 401,
    "viewer": 403,
    "editor": 200,
    "verifier": 200,
    "approver": 200,
    "admin": 200,
}


@pytest.mark.parametrize("identity,expected", _params(STAFF_ONLY))
def test_versions_list_matrix(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    entry_id = entry_factory(state="draft", with_version=True)
    path = f"/api/v1/entries/{entry_id}/versions"
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)
    if expected == 200:
        versions = [row["version"] for row in response.json()["items"]]
        assert 1 in versions


@pytest.mark.parametrize("identity,expected", _params(STAFF_ONLY))
def test_version_detail_matrix(
    matrix_client, matrix_sessions, entry_factory, identity, expected
) -> None:
    entry_id = entry_factory(state="draft", with_version=True)
    path = f"/api/v1/entries/{entry_id}/versions/1"
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)


@pytest.mark.parametrize(
    "path", ["/api/v1/audit", "/api/v1/audit/export.csv", "/api/v1/tasks"]
)
@pytest.mark.parametrize("identity,expected", _params(STAFF_ONLY))
def test_staff_only_endpoints_matrix(
    matrix_client, matrix_sessions, identity, expected, path
) -> None:
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)
    if expected == 200 and path.endswith(".csv"):
        assert "text/csv" in response.headers.get("content-type", "")
        assert response.text.splitlines()[0].startswith("seq,at,actor,actor_roles,action")


# --- §3.6 webhooks (Admin only) --------------------------------------------

ADMIN_ONLY = {
    "anonymous": 401,
    "viewer": 403,
    "editor": 403,
    "verifier": 403,
    "approver": 403,
    "admin": 200,
}


@pytest.mark.parametrize("identity,expected", _params(ADMIN_ONLY))
def test_webhook_list_matrix(matrix_client, matrix_sessions, identity, expected) -> None:
    path = "/api/v1/webhooks"
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)


@pytest.mark.parametrize(
    "identity,expected",
    _params({**ADMIN_ONLY, "admin": 201}),
)
def test_webhook_create_matrix(matrix_client, matrix_sessions, identity, expected) -> None:
    path = "/api/v1/webhooks"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "POST",
        path,
        json={
            "name": f"{PREFIX}webhook-{uuid.uuid4().hex[:8]}",
            "url": "https://example.test/rbac-webhook",
            "events": ["entry.created"],
            "reason": f"RBAC matrix: subscribe as {identity}",
        },
    )
    _assert_status(response, identity, "POST", path, expected)


@pytest.mark.parametrize("identity,expected", _params(ADMIN_ONLY))
def test_webhook_patch_matrix(
    matrix_client, matrix_sessions, webhook_factory, identity, expected
) -> None:
    webhook_id = webhook_factory()
    path = f"/api/v1/webhooks/{webhook_id}"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "PATCH",
        path,
        json={"name": f"RBAC matrix patched by {identity}", "reason": "RBAC matrix: patch"},
    )
    _assert_status(response, identity, "PATCH", path, expected)


@pytest.mark.parametrize(
    "identity,expected",
    _params({**ADMIN_ONLY, "admin": 204}),
)
def test_webhook_delete_matrix(
    matrix_client, matrix_sessions, webhook_factory, identity, expected
) -> None:
    webhook_id = webhook_factory()
    path = f"/api/v1/webhooks/{webhook_id}"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "DELETE",
        path,
        params={"reason": "RBAC matrix: unsubscribe"},
    )
    _assert_status(response, identity, "DELETE", path, expected)


@pytest.mark.parametrize("identity,expected", _params(ADMIN_ONLY))
def test_webhook_test_delivery_matrix(
    matrix_client, matrix_sessions, webhook_factory, identity, expected
) -> None:
    webhook_id = webhook_factory()
    path = f"/api/v1/webhooks/{webhook_id}/test"
    response = _call(matrix_client, matrix_sessions, identity, "POST", path)
    _assert_status(response, identity, "POST", path, expected)
    if expected == 200:
        assert set(response.json()) == {"id", "delivery_id", "status"}


# --- admin session management (Issue #61) ----------------------------------


@pytest.mark.parametrize("identity,expected", _params(ADMIN_ONLY))
def test_admin_session_revoke_matrix(
    matrix_client, matrix_sessions, identity, expected
) -> None:
    path = "/api/v1/admin/sessions/revoke"
    response = _call(
        matrix_client,
        matrix_sessions,
        identity,
        "POST",
        path,
        json={"user_sub": f"{USER_PREFIX}nobody-{uuid.uuid4().hex[:8]}", "reason": "RBAC matrix"},
    )
    _assert_status(response, identity, "POST", path, expected)
    if expected == 200:
        assert response.json()["revoked_count"] == 0


# --- §3.7 auth endpoints ---------------------------------------------------


@pytest.mark.parametrize(
    "identity,expected",
    _params({"anonymous": 401, **{i: 200 for i in ROLE_BY_IDENTITY}}),
)
def test_auth_me_matrix(matrix_client, matrix_sessions, identity, expected) -> None:
    path = "/auth/me"
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)
    if expected == 200:
        assert response.json()["roles"] == [ROLE_BY_IDENTITY[identity]]


@pytest.mark.parametrize("identity,expected", _params({i: 302 for i in IDENTITIES}))
def test_auth_logout_matrix(matrix_client, matrix_sessions, identity, expected) -> None:
    path = "/auth/logout"
    response = _call(matrix_client, matrix_sessions, identity, "GET", path)
    _assert_status(response, identity, "GET", path, expected)


def test_auth_login_get_redirects_to_local_dialog(matrix_client) -> None:
    response = matrix_client.get("/auth/login")
    assert response.status_code == 302
    assert response.headers["location"] == "/?login=1"


def test_local_login_issues_session_with_account_role(
    matrix_client, local_user_factory
) -> None:
    username = local_user_factory(ROLE_VIEWER, prefix="login-ok")
    response = matrix_client.post(
        "/auth/login", json={"username": username, "password": TEST_PASSWORD}
    )
    assert response.status_code == 200, response.text()
    assert response.json()["roles"] == [ROLE_VIEWER]
    session_id = response.cookies.get(SESSION_COOKIE)
    assert session_id, "login must set the opaque session cookie"
    me = matrix_client.get("/auth/me", cookies={SESSION_COOKIE: session_id})
    assert me.status_code == 200
    assert me.json()["roles"] == [ROLE_VIEWER]


def test_local_login_rejects_bad_credentials(matrix_client, local_user_factory) -> None:
    username = local_user_factory(ROLE_EDITOR, prefix="login-bad")
    wrong = matrix_client.post(
        "/auth/login", json={"username": username, "password": "wrong-password-123"}
    )
    assert wrong.status_code == 401
    unknown = matrix_client.post(
        "/auth/login", json={"username": f"{USER_PREFIX}nobody", "password": TEST_PASSWORD}
    )
    assert unknown.status_code == 401


def test_local_login_inactive_and_locked_accounts(
    matrix_client, matrix_db, local_user_factory
) -> None:
    inactive = local_user_factory(ROLE_EDITOR, prefix="login-inactive")
    user = matrix_db.get(LocalUser, inactive)
    user.is_active = False
    matrix_db.commit()
    response = matrix_client.post(
        "/auth/login", json={"username": inactive, "password": TEST_PASSWORD}
    )
    assert response.status_code == 401, "inactive accounts must not reveal their existence"

    locked = local_user_factory(ROLE_EDITOR, prefix="login-locked")
    user = matrix_db.get(LocalUser, locked)
    user.locked_until = _now() + timedelta(minutes=15)
    matrix_db.commit()
    response = matrix_client.post(
        "/auth/login", json={"username": locked, "password": TEST_PASSWORD}
    )
    assert response.status_code == 423


# --- Issue #61: unauthenticated / expired / role changes -------------------


def test_expired_session_is_treated_as_unauthenticated(matrix_client, matrix_db) -> None:
    session_id = _make_session(matrix_db, ROLE_ADMIN, expired=True)
    response = matrix_client.get(
        "/api/v1/audit", cookies={SESSION_COOKIE: session_id}
    )
    assert response.status_code == 401, (
        "an expired session must be unauthenticated (401), never fall back to anonymous"
    )


def test_unknown_role_is_denied_fail_closed(matrix_client, matrix_db) -> None:
    session_id = _make_session(matrix_db, "Catalog.Intruder")
    cookies = {SESSION_COOKIE: session_id}
    assert matrix_client.get("/api/v1/audit", cookies=cookies).status_code == 403
    entry_id = _unique_id("UNKNOWNROLE")
    response = matrix_client.post(
        "/api/v1/entries", json=_entry_body(entry_id), cookies=cookies
    )
    assert response.status_code == 403


def test_local_session_role_is_revalidated_after_interval(
    matrix_client, matrix_db, local_user_factory
) -> None:
    stale = _now() - timedelta(hours=2)

    # Promotion: DB says Admin, stale session still cached Viewer -> upgraded.
    promoted = local_user_factory(ROLE_ADMIN, prefix="recheck-up")
    session_id = _make_session(
        matrix_db,
        ROLE_VIEWER,
        user_sub=f"local:{promoted}",
        last_role_check_at=stale,
    )
    response = matrix_client.get(
        "/api/v1/audit", cookies={SESSION_COOKIE: session_id}
    )
    assert response.status_code == 200, "stale Viewer session must pick up the Admin role"
    matrix_db.expire_all()
    assert matrix_db.get(UserSession, session_id).roles == [ROLE_ADMIN]

    # Demotion: DB says Viewer, stale session still cached Admin -> downgraded.
    demoted = local_user_factory(ROLE_VIEWER, prefix="recheck-down")
    session_id = _make_session(
        matrix_db,
        ROLE_ADMIN,
        user_sub=f"local:{demoted}",
        last_role_check_at=stale,
    )
    response = matrix_client.get(
        "/api/v1/webhooks", cookies={SESSION_COOKIE: session_id}
    )
    assert response.status_code == 403, "stale Admin session must be downgraded to the DB role"
    matrix_db.expire_all()
    assert matrix_db.get(UserSession, session_id).roles == [ROLE_VIEWER]


def test_deactivated_local_account_is_logged_out_on_recheck(
    matrix_client, matrix_db, local_user_factory
) -> None:
    username = local_user_factory(ROLE_EDITOR, prefix="deactivated")
    matrix_db.get(LocalUser, username).is_active = False
    matrix_db.commit()
    session_id = _make_session(
        matrix_db,
        ROLE_EDITOR,
        user_sub=f"local:{username}",
        last_role_check_at=_now() - timedelta(hours=2),
    )
    response = matrix_client.get(
        "/api/v1/audit", cookies={SESSION_COOKIE: session_id}
    )
    assert response.status_code == 401, "a deactivated account's session must be dropped"


def test_role_change_is_cached_until_revoke_then_immediate(
    matrix_client, matrix_db, local_user_factory
) -> None:
    """Issue #61: a just-changed role is bounded by the 1h recheck window;
    the revoke API is the immediate mitigation and is verified explicitly.
    """
    username = local_user_factory(ROLE_ADMIN, prefix="revoke")
    login = matrix_client.post(
        "/auth/login", json={"username": username, "password": TEST_PASSWORD}
    )
    assert login.status_code == 200
    cookie = {SESSION_COOKIE: login.cookies[SESSION_COOKIE]}

    # The account is demoted right after login: the fresh session keeps the
    # cached role (documented LOCAL_ROLE_RECHECK_INTERVAL in web/auth.py).
    user = matrix_db.get(LocalUser, username)
    user.role = ROLE_VIEWER
    matrix_db.commit()
    assert matrix_client.get("/api/v1/webhooks", cookies=cookie).status_code == 200

    # Admin revoke is the immediate mitigation: old cookie is 401 at once.
    admin_cookie = {SESSION_COOKIE: _make_session(matrix_db, ROLE_ADMIN)}
    revoke = matrix_client.post(
        "/api/v1/admin/sessions/revoke",
        json={"user_sub": f"local:{username}", "reason": "RBAC matrix: role downgrade"},
        cookies=admin_cookie,
    )
    assert revoke.status_code == 200
    assert revoke.json()["revoked_count"] >= 1
    assert matrix_client.get("/api/v1/webhooks", cookies=cookie).status_code == 401

    # A fresh login carries the new role and cannot perform admin actions.
    relogin = matrix_client.post(
        "/auth/login", json={"username": username, "password": TEST_PASSWORD}
    )
    assert relogin.status_code == 200
    assert relogin.json()["roles"] == [ROLE_VIEWER]
    new_cookie = {SESSION_COOKIE: relogin.cookies[SESSION_COOKIE]}
    assert (
        matrix_client.post(
            "/api/v1/entries", json=_entry_body(_unique_id("RELOGIN")), cookies=new_cookie
        ).status_code
        == 403
    )
