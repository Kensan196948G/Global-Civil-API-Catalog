"""Unit tests for scripts/audit_retention.py (no database required)."""

from __future__ import annotations

import pytest

from scripts.audit_retention import BUCKETS, bucket_label, build_query


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (0, "0-30d"),
        (30, "0-30d"),
        (31, "31-90d"),
        (90, "31-90d"),
        (91, "91-365d"),
        (365, "91-365d"),
        (366, "366-1095d"),
        (1095, "366-1095d"),
        (1096, ">1095d"),
        (5000, ">1095d"),
    ],
)
def test_bucket_label_boundaries(days: int, expected: str) -> None:
    assert bucket_label(days) == expected


def test_bucket_label_rejects_negative_age() -> None:
    with pytest.raises(ValueError):
        bucket_label(-1)


def test_buckets_are_contiguous() -> None:
    lows = [low for low, _, _ in BUCKETS]
    assert lows == sorted(lows)
    assert BUCKETS[-1][1] is None


def test_query_is_read_only() -> None:
    query = build_query().lower()
    for forbidden in ("delete", "update", "insert", "drop", "truncate"):
        assert forbidden not in query
    assert "from audit_log" in query
    assert "count(*)" in query
