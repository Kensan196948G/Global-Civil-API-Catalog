"""Unit tests for scripts/triage_unverified.py."""

from __future__ import annotations

from scripts.triage_unverified import (
    BLOCKED_BY_STATUS,
    NEEDS_ENDPOINT,
    READY,
    RESERVED,
    build_report,
    classify,
    render_markdown,
)


def _item(
    api_id: str,
    status: str = "接続候補",
    endpoint: str | None = None,
) -> dict:
    item = {
        "id": api_id,
        "name": f"name-{api_id}",
        "connection_status": status,
        "official_url": "https://example.test",
    }
    if endpoint:
        item["sample_endpoint"] = endpoint
    return item


def test_classify_ready_when_status_and_endpoint_are_accepted() -> None:
    assert classify(_item("A", endpoint="https://example.test/a")) == READY
    assert classify(_item("A", endpoint=None) | {"endpoint_template": "/x"}) == READY


def test_classify_reserved_takes_precedence() -> None:
    assert classify(_item("B", status="保留", endpoint="https://example.test/b")) == RESERVED


def test_classify_blocked_by_status() -> None:
    # 調査中 with an endpoint: the verifier will not pick it up until the
    # status is accepted, so endpoint presence alone must not mark it ready.
    assert (
        classify(_item("C", status="調査中", endpoint="https://example.test/c"))
        == BLOCKED_BY_STATUS
    )


def test_classify_needs_endpoint() -> None:
    assert classify(_item("D", status="接続候補")) == NEEDS_ENDPOINT


def test_build_report_counts_and_excludes_verified() -> None:
    catalog = [
        _item("A", endpoint="https://example.test/a"),          # ready
        _item("B", status="保留"),                                # reserved
        _item("C", status="調査中", endpoint="https://x.test"),   # blocked
        _item("D", status="接続候補"),                            # needs endpoint
        _item("E", endpoint="https://example.test/e"),          # verified -> excluded
    ]
    results = [{"api_id": "E", "result": "success", "verified_at": "2026-12-07T00:00:00+00:00"}]
    report = build_report(catalog, results)
    assert report["total_catalog"] == 5
    assert report["verified"] == 1
    assert report["unverified"] == 4
    assert report["buckets"] == {READY: 1, BLOCKED_BY_STATUS: 1, NEEDS_ENDPOINT: 1, RESERVED: 1}


def test_markdown_contains_all_sections() -> None:
    report = build_report(
        [
            _item("A", endpoint="https://x.test"),
            _item("B", status="保留"),
            _item("C", status="調査中", endpoint="https://x.test"),
            _item("D", status="接続候補"),
        ],
        [],
    )
    text = render_markdown(report)
    for heading in ("## ready", "## blocked_by_status", "## needs_endpoint", "## reserved"):
        assert heading in text
    for api_id in ("A", "B", "C", "D"):
        assert f"`{api_id}`" in text
