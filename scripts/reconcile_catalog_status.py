"""最新の検証結果にもとづいて台帳の鮮度・到達ステータスを是正する。

背景（品質課題 H-9 / H-10）:

* H-9: ``last_checked_at`` が全レコードで固定日付のままで、実際の最終確認日を
  反映していなかった。検証を実行しても台帳の鮮度が更新されない。
* H-10: 最新の実接続検証が ``success`` なのに ``connection_status`` が
  ``調査中`` / ``接続候補`` のまま残り、到達済みのAPIが候補として扱われていた。

是正ルール（説明可能・自動降格なし）:

1. ``last_checked_at``: 最新の verification result がある項目だけ、``verified_at``
   を UTC 日付（YYYY-MM-DD）に変換して更新する。結果が無い項目は変更しない
   （検証していない日付を書かない）。
2. 昇格: 最新 result が ``success`` かつ現在の status が ``調査中`` / ``接続候補``
   なら ``接続検証済`` に引き上げる。
3. 降格は行わない。失敗していても「利用をやめる」はビジネス判断であり、
   ``失敗 = 降格`` と機械的に決めると誤って運用中のAPIを候補に落とす。
   降格候補は warning として列挙し、人間のレビューに委ねる。

実行:

    python scripts/reconcile_catalog_status.py            # dry-run（既定・書込なし）
    python scripts/reconcile_catalog_status.py --write    # 台帳を更新

``--write`` 後は ``score_catalog.py --write`` → ``export_markdown.py`` →
``validate_catalog.py`` の順で再生成・検証する（docs/api-lifecycle.md 参照）。
"""

from __future__ import annotations

import argparse
import copy
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.catalog_utils import (  # noqa: E402
    CATALOG_PATH,
    VERIFICATION_PATH,
    latest_verification_by_api,
    load_catalog,
    load_verification_results,
    write_json,
)

# 検証が成功したら到達してよいステータス（docs/api-lifecycle.md §6）。
PROMOTABLE_STATUSES = frozenset({"調査中", "接続候補"})
PROMOTED_STATUS = "接続検証済"

# 到達済みを意味するステータス。最新結果が失敗でも自動降格しないが、
# 「検証済みなのに失敗している」ものは warning として人間へ渡す。
VERIFIED_STATUSES = frozenset({"接続検証済", "実装接続済", "本格利用候補"})


@dataclass(frozen=True)
class FieldChange:
    """1 レコード・1 フィールドの変更。"""

    api_id: str
    field_name: str
    before: str
    after: str


@dataclass
class ReconciliationPlan:
    """台帳へ適用する変更一式（適用前のカタログは変更しない）。"""

    checked_at_updates: list[FieldChange] = field(default_factory=list)
    promotions: list[FieldChange] = field(default_factory=list)
    demotion_warnings: list[FieldChange] = field(default_factory=list)
    unchanged_no_result: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, int]:
        return {
            "last_checked_at_updates": len(self.checked_at_updates),
            "promotions": len(self.promotions),
            "demotion_warnings": len(self.demotion_warnings),
            "unchanged_no_result": len(self.unchanged_no_result),
        }


def utc_date(verified_at: str) -> str:
    """ISO8601 の ``verified_at`` を UTC の YYYY-MM-DD へ正規化する。"""
    parsed = datetime.fromisoformat(verified_at)
    if parsed.tzinfo is None:
        # タイムゾーン無しは UTC とみなす（既存データはすべて +00:00 付き）。
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).date().isoformat()


def build_plan(
    catalog: list[dict[str, Any]],
    verification_results: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], ReconciliationPlan]:
    """是正後のカタログ（deep copy）と変更計画を返す。入力を破壊しない。"""
    updated_catalog = copy.deepcopy(catalog)
    latest = latest_verification_by_api(verification_results)
    plan = ReconciliationPlan()

    for item in updated_catalog:
        api_id = str(item["id"])
        latest_result = latest.get(api_id)
        if latest_result is None:
            plan.unchanged_no_result.append(api_id)
            continue

        checked_at = utc_date(str(latest_result["verified_at"]))
        current_checked_at = str(item.get("last_checked_at", ""))
        if current_checked_at != checked_at:
            plan.checked_at_updates.append(
                FieldChange(api_id, "last_checked_at", current_checked_at, checked_at)
            )
            item["last_checked_at"] = checked_at

        status = str(item.get("connection_status", ""))
        result = str(latest_result.get("result", ""))
        if result == "success" and status in PROMOTABLE_STATUSES:
            plan.promotions.append(
                FieldChange(api_id, "connection_status", status, PROMOTED_STATUS)
            )
            item["connection_status"] = PROMOTED_STATUS
        elif result != "success" and status in VERIFIED_STATUSES:
            # 自動降格はしない。人間が確認するための候補として列挙する。
            plan.demotion_warnings.append(
                FieldChange(api_id, "connection_status", status, f"latest={result}")
            )

    return updated_catalog, plan


def status_counts(catalog: list[dict[str, Any]]) -> dict[str, int]:
    return dict(sorted(Counter(str(item.get("connection_status", "")) for item in catalog).items()))


def format_plan(
    catalog: list[dict[str, Any]],
    updated_catalog: list[dict[str, Any]],
    plan: ReconciliationPlan,
    *,
    catalog_path: Path,
    verification_path: Path,
    write: bool,
) -> str:
    mode = "write" if write else "dry-run"
    summary = plan.summary()
    lines = [
        f"reconcile_catalog_status: {mode}",
        f"  catalog: {catalog_path} ({len(catalog)} records)",
        f"  verification: {verification_path}",
        "",
        f"last_checked_at updates: {summary['last_checked_at_updates']}",
    ]
    for change in plan.checked_at_updates:
        lines.append(f"  {change.api_id}: {change.before} -> {change.after}")

    lines.append("")
    lines.append(
        f"promotions ({'/'.join(sorted(PROMOTABLE_STATUSES))} -> {PROMOTED_STATUS}): "
        f"{summary['promotions']}"
    )
    for change in plan.promotions:
        lines.append(f"  {change.api_id}: {change.before} -> {change.after}")

    lines.append("")
    lines.append(
        f"demotion candidates (not applied automatically): {summary['demotion_warnings']}"
    )
    for change in plan.demotion_warnings:
        lines.append(
            f"  WARNING {change.api_id}: status='{change.before}' but {change.after}"
        )

    lines.append("")
    lines.append(
        f"unchanged (no verification result): {summary['unchanged_no_result']}"
    )
    lines.append(f"status counts before: {status_counts(catalog)}")
    lines.append(f"status counts after:  {status_counts(updated_catalog)}")
    lines.append("")
    lines.append(
        "Applied --write." if write else "Dry-run: no files written. Use --write to apply."
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="最新検証結果から last_checked_at を更新し、成功済みを接続検証済へ昇格する。"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        dest="write",
        action="store_false",
        help="変更内容の表示のみ（既定）",
    )
    mode.add_argument(
        "--write",
        dest="write",
        action="store_true",
        help="data/api_catalog.json を更新する",
    )
    parser.set_defaults(write=False)
    args = parser.parse_args(argv)

    catalog = load_catalog(CATALOG_PATH)
    verification_results = load_verification_results(VERIFICATION_PATH)
    updated_catalog, plan = build_plan(catalog, verification_results)

    print(
        format_plan(
            catalog,
            updated_catalog,
            plan,
            catalog_path=CATALOG_PATH,
            verification_path=VERIFICATION_PATH,
            write=args.write,
        )
    )

    if args.write:
        write_json(CATALOG_PATH, updated_catalog)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
