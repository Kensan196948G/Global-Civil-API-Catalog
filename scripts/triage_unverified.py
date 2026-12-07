"""Classify catalog records that have no verification result yet.

The weekly verifier only checks records whose ``connection_status`` is in an
accepted set (``接続候補`` / ``接続検証済`` / ``実装接続済`` / ``本格利用候補``).
Everything else silently accumulates as "unverified", which hides *why* it is
unverified. This script turns that residue into an actionable triage list:

* ``ready``             — status is accepted and an endpoint exists
* ``blocked_by_status`` — endpoint exists but the status is outside the
                          verifier's accepted set (e.g. 調査中)
* ``needs_endpoint``    — status is accepted but no endpoint is recorded
* ``reserved``          — status is 保留 (deliberately parked)

Usage:
    python scripts/triage_unverified.py [--json-out F] [--md-out F]

Read-only. Exit 0 on success.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.catalog_utils import (  # noqa: E402
    load_catalog,
    load_verification_results,
)

ACCEPTED_STATUSES = frozenset({"接続候補", "接続検証済", "実装接続済", "本格利用候補"})
RESERVED_STATUS = "保留"

READY = "ready"
BLOCKED_BY_STATUS = "blocked_by_status"
NEEDS_ENDPOINT = "needs_endpoint"
RESERVED = "reserved"
BUCKET_ORDER = (READY, BLOCKED_BY_STATUS, NEEDS_ENDPOINT, RESERVED)

NEXT_ACTION = {
    READY: "次回の検証バッチで実行する（ステータス・エンドポイントとも条件を満たす）",
    BLOCKED_BY_STATUS: (
        "検証対象に含めるかステータスを決める"
        "（run_verification は接続候補等のみ対象）"
    ),
    NEEDS_ENDPOINT: "公式ドキュメントからエンドポイントを調査して登録する",
    RESERVED: "保留理由を見直す（解除する場合のみ検証対象へ）",
}


def has_endpoint(item: dict[str, Any]) -> bool:
    return bool(item.get("sample_endpoint") or item.get("endpoint_template"))


def classify(item: dict[str, Any]) -> str:
    """Return one of ``ready`` / ``blocked_by_status`` / ``needs_endpoint`` / ``reserved``."""
    status = str(item.get("connection_status", ""))
    if status == RESERVED_STATUS:
        return RESERVED
    if status not in ACCEPTED_STATUSES:
        return BLOCKED_BY_STATUS
    if not has_endpoint(item):
        return NEEDS_ENDPOINT
    return READY


def build_report(catalog: list[dict[str, Any]], results: list[dict[str, Any]]) -> dict[str, Any]:
    verified = {str(r.get("api_id")) for r in results}
    items = []
    for item in catalog:
        api_id = str(item.get("id", ""))
        if api_id in verified:
            continue
        bucket = classify(item)
        items.append(
            {
                "id": api_id,
                "name": item.get("name", ""),
                "status": item.get("connection_status", ""),
                "bucket": bucket,
                "official_url": item.get("official_url", ""),
                "has_endpoint": has_endpoint(item),
                "next_action": NEXT_ACTION[bucket],
            }
        )
    counts = Counter(item["bucket"] for item in items)
    items.sort(key=lambda entry: (BUCKET_ORDER.index(entry["bucket"]), entry["id"]))
    return {
        "total_catalog": len(catalog),
        "verified": len(verified),
        "unverified": len(items),
        "buckets": {bucket: counts[bucket] for bucket in BUCKET_ORDER},
        "items": items,
    }


def _table(items: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| ID | 状態 | endpoint | 公式URL | 次のアクション |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in items:
        endpoint = "あり" if item["has_endpoint"] else "なし"
        lines.append(
            f"| `{item['id']}` | {item['status']} | {endpoint} | "
            f"{item['official_url']} | {item['next_action']} |"
        )
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    counts = report["buckets"]
    lines = [
        "# 未検証レコードのトリアージ",
        "",
        f"- 台帳: {report['total_catalog']} 件 / 検証済み: {report['verified']} 件"
        f" / 未検証: {report['unverified']} 件",
        f"- ready: {counts[READY]} / blocked_by_status: {counts[BLOCKED_BY_STATUS]}"
        f" / needs_endpoint: {counts[NEEDS_ENDPOINT]} / reserved: {counts[RESERVED]}",
        "",
        "## ready（次回の検証で実行可能）",
        "",
        *_table([item for item in report["items"] if item["bucket"] == READY]),
        "",
        "## blocked_by_status（ステータス判断が必要）",
        "",
        *_table([item for item in report["items"] if item["bucket"] == BLOCKED_BY_STATUS]),
        "",
        "## needs_endpoint（エンドポイント調査が必要）",
        "",
        *_table([item for item in report["items"] if item["bucket"] == NEEDS_ENDPOINT]),
        "",
        "## reserved（意図的な保留）",
        "",
        *_table([item for item in report["items"] if item["bucket"] == RESERVED]),
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify unverified catalog records.")
    parser.add_argument("--json-out")
    parser.add_argument("--md-out")
    args = parser.parse_args(argv)
    report = build_report(load_catalog(), load_verification_results())
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.md_out:
        Path(args.md_out).write_text(render_markdown(report), encoding="utf-8")
    if not args.json_out and not args.md_out:
        print(render_markdown(report))
    counts = report["buckets"]
    print(
        f"unverified={report['unverified']} ready={counts[READY]} "
        f"blocked_by_status={counts[BLOCKED_BY_STATUS]} "
        f"needs_endpoint={counts[NEEDS_ENDPOINT]} reserved={counts[RESERVED]}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
