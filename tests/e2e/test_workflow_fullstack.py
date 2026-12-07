"""Full-stack browser E2E: login → create → review → approve → audit CSV.

Covers the happy path plus the negative / authorization paths introduced for
the QA automation batch:

* review NG (``send_back``) → resubmit, driven by the actual role accounts
  (editor/verifier), with the audit trail checked per actor/reason/transition;
* viewer cannot write (UI hidden *and* the direct API call is 403);
* duplicate registration of the same entry id is rejected (409).

Webhook deliveries and the audit log are verified from real HTTP responses /
the demo echo log instead of from DOM rendering alone.

Requires a running demo stack (web + api + Postgres + webhook echo) and
``E2E_FULLSTACK_URL`` (set by the e2e-fullstack CI job or by
``scripts/run_demo_stack.sh`` + export). The stack must run with
``CATALOG_AUTH_BYPASS=false`` so the login dialog is exercised; the CI job
does not enable the demo bypass.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

DEMO_PASSWORD = "DemoPassw0rd!2026"
# Fictional demo webhook secret from scripts/seed_demo_data.py (never a real
# secret; the demo stack is local-only).
DEMO_WEBHOOK_SECRET = "demo-webhook-secret-2026"
WEBHOOK_LOG = ROOT / "data" / "demo" / "webhook_deliveries.jsonl"


# --- helpers ---------------------------------------------------------------


def _base_url() -> str:
    base_url = os.environ.get("E2E_FULLSTACK_URL", "")
    if not base_url:
        pytest.skip("E2E_FULLSTACK_URL not set")
    return base_url.rstrip("/")


def _new_entry_id(prefix: str) -> str:
    """Fictional, run-unique id (the demo DB may outlive a single run)."""
    return f"E2E-{prefix}-{uuid.uuid4().hex[:8].upper()}"


def _login(page, base_url: str, username: str, display_name: str) -> None:
    page.goto(base_url)
    page.click("#loginButton")
    page.wait_for_selector("#loginDialog[open]")
    page.fill("#loginUsername", username)
    page.fill("#loginPassword", DEMO_PASSWORD)
    page.click("#loginSubmit")
    page.wait_for_selector("#userBox:not([hidden])")
    page.wait_for_selector(f"#userName:has-text('{display_name}')")


def _open_manage(page) -> None:
    page.click("#navManage")
    page.wait_for_selector("#tasksPanel:not([hidden])")
    page.wait_for_selector("#manageRows tr")


def _fill_entry_form(page, entry_id: str, reason: str) -> None:
    page.click("#newEntryButton")
    page.wait_for_selector("#entryFormPanel:not([hidden])")
    page.fill("#entryForm [name=id]", entry_id)
    page.fill("#entryForm [name=name]", f"E2E デモエントリ（架空） {entry_id}")
    page.fill("#entryForm [name=category]", "テスト")
    page.fill("#entryForm [name=provider]", "E2Eデモ提供者（架空）")
    page.fill("#entryForm [name=provider_type]", "official")
    page.fill("#entryForm [name=official_url]", "https://example.test/e2e")
    page.fill("#entryForm [name=document_url]", "https://example.test/e2e/docs")
    page.select_option("#entryForm [name=api_key_required]", "not_required")
    page.select_option("#entryForm [name=connection_status]", "未調査")
    page.fill("#entryForm [name=reason]", reason)


def _create_entry(page, entry_id: str, reason: str) -> None:
    _fill_entry_form(page, entry_id, reason)
    page.click("#entryFormSubmit")
    page.wait_for_selector("#manageNotice:has-text('登録しました')")
    page.wait_for_selector(f"#manageRows tr:has-text('{entry_id}')")


def _transition(page, entry_id: str, action: str, reason: str, state_label: str) -> None:
    row = page.locator(f"#manageRows tr:has-text('{entry_id}')")
    row.locator(f'button[data-act="transition"][data-action="{action}"]').click()
    page.wait_for_selector("#reasonDialog[open]")
    page.fill("#reasonInput", reason)
    page.click("#reasonConfirm")
    # The notice is rewritten by the transition handler once the API call
    # returns (the reason dialog is already closed at that point), so waiting
    # for the target state label also waits for the reload.
    page.wait_for_selector(f"#manageNotice:has-text('{state_label}')")


def _entry_payload(entry_id: str) -> dict:
    """Minimal valid EntryCreate body for direct-API assertions."""
    return {
        "id": entry_id,
        "name": f"E2E デモエントリ（架空） {entry_id}",
        "category": "テスト",
        "provider": "E2Eデモ提供者（架空）",
        "provider_type": "official",
        "official_url": "https://example.test/e2e",
        "document_url": "https://example.test/e2e/docs",
        "api_key_required": "not_required",
        "connection_status": "未調査",
        "reason": "E2E: 架空データの登録",
    }


def _webhook_offset() -> int:
    return WEBHOOK_LOG.stat().st_size if WEBHOOK_LOG.exists() else 0


def _webhook_deliveries(offset: int) -> list[dict]:
    if not WEBHOOK_LOG.exists():
        return []
    records: list[dict] = []
    with WEBHOOK_LOG.open(encoding="utf-8") as handle:
        handle.seek(offset)
        for line in handle:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _deliveries_for(records: list[dict], entry_id: str) -> list[tuple[dict, dict]]:
    matches = []
    for record in records:
        body = json.loads(record["body"])
        if body.get("data", {}).get("record_id") == entry_id:
            matches.append((record, body))
    return matches


def _audit_items(page, base_url: str, entry_id: str) -> list[dict]:
    response = page.request.get(
        f"{base_url}/api/v1/audit", params={"record_id": entry_id, "limit": 500}
    )
    assert response.ok, response.text()
    return response.json()["items"]


def _assert_signed_delivery(record: dict) -> None:
    expected = hmac.new(
        DEMO_WEBHOOK_SECRET.encode("utf-8"),
        record["body"].encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert record["signature"] == f"sha256={expected}", (
        f"webhook signature mismatch for delivery {record['delivery_id']}"
    )
    assert record["event"] == json.loads(record["body"])["event"]


# --- happy path ------------------------------------------------------------


@pytest.mark.e2e
def test_login_create_transition_approve_and_audit(app_page) -> None:
    page = app_page
    base_url = _base_url()

    webhook_offset = _webhook_offset()
    entry_id = _new_entry_id("FLOW")

    _login(page, base_url, "demo-admin", "デモ管理者")
    _open_manage(page)
    assert page.locator("#taskCount").inner_text() != "0件"

    # Create a demo entry (draft).
    _create_entry(page, entry_id, "E2Eデモ用の登録（架空）")

    # Review flow: submit → review_ok → approve (Admin can drive all states).
    _transition(page, entry_id, "submit", "E2E: レビュー依頼（デモ）", "レビュー中")
    _transition(page, entry_id, "review_ok", "E2E: レビューOK（デモ）", "承認待ち")
    _transition(page, entry_id, "approve", "E2E: 承認・公開（デモ）", "公開中")

    # --- webhook contents (real deliveries recorded by the echo server) ---
    deliveries = _deliveries_for(_webhook_deliveries(webhook_offset), entry_id)
    assert deliveries, f"no webhook delivery recorded for {entry_id}"
    assert [body["event"] for _, body in deliveries] == [
        "entry.created",
        "entry.workflow_transition",
        "entry.workflow_transition",
        "entry.workflow_transition",
    ]
    assert [(body["data"]["from"], body["data"]["to"]) for _, body in deliveries[1:]] == [
        ("draft", "in_review"),
        ("in_review", "pending_approval"),
        ("pending_approval", "published"),
    ]
    for record, body in deliveries:
        _assert_signed_delivery(record)
        assert body["data"]["actor"] == "local:demo-admin"
    reasons = [body["data"]["reason"] for _, body in deliveries[1:]]
    assert reasons == [
        "E2E: レビュー依頼（デモ）",
        "E2E: レビューOK（デモ）",
        "E2E: 承認・公開（デモ）",
    ]

    # --- audit trail: actor / reason / state transition ---
    audit = _audit_items(page, base_url, entry_id)
    transitions = [row for row in audit if row["action"] == "workflow_transition"]
    assert len(transitions) >= 3
    newest = transitions[:3]  # API returns seq DESC (newest first)
    assert [row["diff"]["state"] for row in newest] == [
        {"before": "pending_approval", "after": "published"},
        {"before": "in_review", "after": "pending_approval"},
        {"before": "draft", "after": "in_review"},
    ]
    assert [row["reason"] for row in newest] == [
        "E2E: 承認・公開（デモ）",
        "E2E: レビューOK（デモ）",
        "E2E: レビュー依頼（デモ）",
    ]
    assert all(row["actor"] == "local:demo-admin" for row in newest)
    assert all(row["actor_roles"] == ["Catalog.Admin"] for row in newest)

    # Audit CSV download (UI link) + contents (not just the filename).
    with page.expect_download() as download_info:
        page.click("#auditCsvLink")
    download = download_info.value
    assert download.suggested_filename == "catalog_audit_log.csv"
    csv_text = Path(download.path()).read_text(encoding="utf-8")
    header = csv_text.splitlines()[0]
    assert header == "seq,at,actor,actor_roles,action,record_id,reason,diff"
    assert entry_id in csv_text
    assert "E2E: 承認・公開（デモ）" in csv_text
    assert "local:demo-admin" in csv_text


# --- review NG (send_back) → resubmit, role accounts + audit trail ---------


@pytest.mark.e2e
def test_send_back_then_resubmit_is_audited_per_actor(app_page, browser) -> None:
    base_url = _base_url()
    entry_id = _new_entry_id("NG")
    editor_page = app_page

    # Editor creates and submits.
    _login(editor_page, base_url, "demo-editor", "デモ編集者")
    _open_manage(editor_page)
    _create_entry(editor_page, entry_id, "E2E: 差戻し検証用の登録（架空）")
    _transition(editor_page, entry_id, "submit", "E2E: レビュー依頼（架空）", "レビュー中")

    # Verifier sends the entry back (review NG).
    verifier_context = browser.new_context()
    try:
        verifier_page = verifier_context.new_page()
        _login(verifier_page, base_url, "demo-verifier", "デモ検証者")
        _open_manage(verifier_page)
        _transition(
            verifier_page,
            entry_id,
            "send_back",
            "E2E: 記入不足のため差戻し（架空）",
            "下書き",
        )
        audit = _audit_items(verifier_page, base_url, entry_id)
        latest = next(row for row in audit if row["action"] == "workflow_transition")
        assert latest["actor"] == "local:demo-verifier"
        assert latest["actor_roles"] == ["Catalog.Verifier"]
        assert latest["reason"] == "E2E: 記入不足のため差戻し（架空）"
        assert latest["diff"]["state"] == {"before": "in_review", "after": "draft"}
    finally:
        verifier_context.close()

    # Editor sees the rejected draft again and resubmits it.
    editor_page.reload()
    _open_manage(editor_page)
    _transition(editor_page, entry_id, "submit", "E2E: 修正後の再提出（架空）", "レビュー中")

    audit = _audit_items(editor_page, base_url, entry_id)
    transitions = [row for row in audit if row["action"] == "workflow_transition"]
    assert [row["actor"] for row in transitions[:3]] == [
        "local:demo-editor",
        "local:demo-verifier",
        "local:demo-editor",
    ]
    assert [row["actor_roles"] for row in transitions[:3]] == [
        ["Catalog.Editor"],
        ["Catalog.Verifier"],
        ["Catalog.Editor"],
    ]
    assert [row["reason"] for row in transitions[:3]] == [
        "E2E: 修正後の再提出（架空）",
        "E2E: 記入不足のため差戻し（架空）",
        "E2E: レビュー依頼（架空）",
    ]
    assert [row["diff"]["state"] for row in transitions[:3]] == [
        {"before": "draft", "after": "in_review"},
        {"before": "in_review", "after": "draft"},
        {"before": "draft", "after": "in_review"},
    ]

    # The audit CSV must carry the same actor/reason evidence.
    csv_response = editor_page.request.get(f"{base_url}/api/v1/audit/export.csv")
    assert csv_response.ok
    csv_text = csv_response.text()
    assert entry_id in csv_text
    assert "local:demo-verifier" in csv_text
    assert "E2E: 記入不足のため差戻し（架空）" in csv_text


# --- authorization: viewer cannot write ------------------------------------


@pytest.mark.e2e
def test_viewer_cannot_create_entry_ui_or_api(app_page) -> None:
    base_url = _base_url()
    page = app_page
    _login(page, base_url, "demo-viewer", "デモ閲覧者")

    # The staff-only management UI is not rendered for a viewer.
    assert page.locator("#navManage").is_hidden()
    assert page.locator("#newEntryButton").is_hidden()

    # The server-side RBAC is the real boundary: a direct API write is 403.
    attempted_id = _new_entry_id("VIEWER")
    response = page.request.post(
        f"{base_url}/api/v1/entries", data=_entry_payload(attempted_id)
    )
    assert response.status == 403, response.text()
    assert response.json()["detail"] == "insufficient role"
    assert (
        page.request.get(f"{base_url}/api/v1/entries", params={"keyword": attempted_id})
        .json()["total"]
        == 0
    ), "viewer-written entry must not exist"

    # Staff-only audit API is denied too, while public reads stay allowed.
    assert page.request.get(f"{base_url}/api/v1/audit").status == 403
    assert page.request.get(f"{base_url}/api/v1/entries").status == 200


# --- duplicate registration (double submit) --------------------------------


@pytest.mark.e2e
def test_duplicate_entry_id_is_rejected(app_page) -> None:
    base_url = _base_url()
    page = app_page
    _login(page, base_url, "demo-editor", "デモ編集者")
    _open_manage(page)

    entry_id = _new_entry_id("DUP")
    _create_entry(page, entry_id, "E2E: 二重登録検証用の登録（架空）")

    # Re-submit the same id through the form: the API 409 is surfaced in the
    # form error area (the browser never sends a second create).
    _fill_entry_form(page, entry_id, "E2E: 同一IDの再登録（架空）")
    page.click("#entryFormSubmit")
    page.wait_for_selector("#entryFormError:not([hidden])")
    assert "already exists" in page.locator("#entryFormError").inner_text()

    # The server, not only the form, rejects the duplicate.
    response = page.request.post(
        f"{base_url}/api/v1/entries", data=_entry_payload(entry_id)
    )
    assert response.status == 409, response.text()
    assert "already exists" in response.json()["detail"]

    # Exactly one row exists for this id.
    listing = page.request.get(
        f"{base_url}/api/v1/entries", params={"keyword": entry_id}
    )
    assert listing.ok
    assert listing.json()["total"] == 1
