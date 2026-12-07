"""Read-only audit-log retention report.

The audit table is append-only and contains personal data (``client_ip``), so
"how old is it and what would a 3-year retention policy affect?" must be
answerable without deleting anything. This script prints counts by age bucket
and the number of rows past the configured retention window.

Usage:
    python scripts/audit_retention.py [--json] [--retention-days 1095]

Exit codes:
    0  report produced
    1  database unreachable

No DELETE/UPDATE is ever issued. Retention enforcement remains a human/DBA
procedure documented in ``docs/usage-policy.md``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

BUCKETS: tuple[tuple[int, int | None, str], ...] = (
    (0, 30, "0-30d"),
    (31, 90, "31-90d"),
    (91, 365, "91-365d"),
    (366, 1095, "366-1095d"),
    (1096, None, ">1095d"),
)


def bucket_label(days: int) -> str:
    """Return the age-bucket label for a whole-day age (testable, pure)."""
    if days < 0:
        raise ValueError("age cannot be negative")
    for low, high, label in BUCKETS:
        if high is None and days >= low:
            return label
        if high is not None and low <= days <= high:
            return label
    raise AssertionError(f"unreachable bucket for {days}")


def _bucket_filters(alias: str) -> list[str]:
    parts = []
    for low, high, label in BUCKETS:
        safe = label.replace('"', "")
        if high is None:
            parts.append(
                f"count(*) FILTER (WHERE {alias} < now() - interval '{low} days') "
                f'AS "{safe}"'
            )
        else:
            parts.append(
                f"count(*) FILTER (WHERE {alias} >= now() - interval '{high + 1} days' "
                f"AND {alias} < now() - interval '{low} days') AS \"{safe}\""
            )
    return parts


def build_query() -> str:
    selects = ", ".join(_bucket_filters("at"))
    return (
        "SELECT count(*) AS total, min(at) AS oldest, max(at) AS newest, "
        f"{selects} FROM audit_log"
    )


def report(retention_days: int) -> dict[str, Any]:
    from sqlalchemy import create_engine, text

    url = os.environ.get("CATALOG_DATABASE_URL", "")
    if not url:
        raise RuntimeError("CATALOG_DATABASE_URL is not set")
    engine = create_engine(url)
    with engine.connect() as conn:
        row = conn.execute(text(build_query())).mappings().one()
        over = conn.execute(
            text("SELECT count(*) FROM audit_log WHERE at < now() - make_interval(days => :days)"),
            {"days": retention_days},
        ).scalar_one()
    data = dict(row)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "retention_days": retention_days,
        "total": data["total"],
        "oldest": data["oldest"].isoformat() if data["oldest"] else None,
        "newest": data["newest"].isoformat() if data["newest"] else None,
        "buckets": {label: data.get(label, 0) for _, _, label in BUCKETS},
        "over_retention": over,
        "action": "report-only (no rows are deleted by this script)",
    }


def _print_human(data: dict[str, Any]) -> None:
    print(f"audit_log total={data['total']} oldest={data['oldest']} newest={data['newest']}")
    for label, count in data["buckets"].items():
        print(f"  {label:>12}: {count}")
    print(f"over_retention(>{data['retention_days']}d)={data['over_retention']}")
    print(data["action"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only audit_log retention report.")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--retention-days", type=int, default=1095)
    args = parser.parse_args(argv)
    try:
        data = report(args.retention_days)
    except Exception as exc:  # noqa: BLE001 - report the failure, do not traceback
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        _print_human(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
