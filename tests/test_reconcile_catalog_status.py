"""scripts/reconcile_catalog_status.py の単体テスト。

固定する振る舞い:

* 最新 result=success かつ 調査中/接続候補 → 接続検証済へ昇格する。
* last_checked_at は verified_at の **UTC 日付** で更新する（オフセットを畳む）。
* 検証結果が無いレコードは last_checked_at も status も変えない
  （検証していない日付を書かない）。
* 失敗・warning でも**自動降格しない**。到達済みステータスに付いている場合だけ
  warning として列挙する。
* dry-run はファイルを書かず、--write だけが永続化する（冪等）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import scripts.reconcile_catalog_status as reconcile
from scripts.reconcile_catalog_status import (
    build_plan,
    main,
    utc_date,
)


def _catalog_item(
    api_id: str = "API-001",
    *,
    status: str = "接続候補",
    last_checked_at: str = "2026-06-18",
) -> dict:
    return {
        "id": api_id,
        "name": "テストAPI",
        "connection_status": status,
        "last_checked_at": last_checked_at,
    }


def _verification(
    api_id: str = "API-001",
    *,
    result: str = "success",
    verified_at: str = "2026-12-07T02:10:37+00:00",
) -> dict:
    return {
        "id": f"VERIFY-{api_id}",
        "api_id": api_id,
        "verified_at": verified_at,
        "result": result,
    }


# --------------------------------------------------------------------------- #
# 昇格・鮮度更新
# --------------------------------------------------------------------------- #
def test_promotes_success_candidate_and_updates_last_checked_at() -> None:
    catalog = [_catalog_item(status="接続候補")]
    updated, plan = build_plan(catalog, [_verification(result="success")])

    assert updated[0]["connection_status"] == "接続検証済"
    assert updated[0]["last_checked_at"] == "2026-12-07"
    assert len(plan.promotions) == 1
    assert plan.promotions[0].before == "接続候補"
    assert plan.promotions[0].after == "接続検証済"
    assert len(plan.checked_at_updates) == 1


def test_promotes_from_investigating_status() -> None:
    catalog = [_catalog_item(status="調査中")]
    updated, plan = build_plan(catalog, [_verification(result="success")])

    assert updated[0]["connection_status"] == "接続検証済"
    assert len(plan.promotions) == 1


@pytest.mark.parametrize("status", ["接続検証済", "実装接続済", "本格利用候補", "保留", "除外"])
def test_does_not_promote_already_reached_statuses(status: str) -> None:
    catalog = [_catalog_item(status=status)]
    updated, plan = build_plan(catalog, [_verification(result="success")])

    assert updated[0]["connection_status"] == status
    assert plan.promotions == []
    # 到達済みでも last_checked_at は鮮度として更新する。
    assert updated[0]["last_checked_at"] == "2026-12-07"


# --------------------------------------------------------------------------- #
# 非success: 自動降格しない / warning 列挙
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("result", ["warning", "failure", "skipped"])
def test_does_not_promote_non_success_result(result: str) -> None:
    catalog = [_catalog_item(status="接続候補")]
    updated, plan = build_plan(catalog, [_verification(result=result)])

    assert updated[0]["connection_status"] == "接続候補"
    assert plan.promotions == []
    # 検証は実施しているので鮮度は更新する。
    assert updated[0]["last_checked_at"] == "2026-12-07"


@pytest.mark.parametrize("status", ["接続検証済", "実装接続済", "本格利用候補"])
def test_warns_but_never_demotes_verified_status_on_failure(status: str) -> None:
    catalog = [_catalog_item(status=status)]
    updated, plan = build_plan(catalog, [_verification(result="failure")])

    assert updated[0]["connection_status"] == status  # 自動降格しない
    assert len(plan.demotion_warnings) == 1
    assert plan.demotion_warnings[0].api_id == "API-001"
    assert plan.demotion_warnings[0].before == status


def test_candidate_with_failure_is_not_a_demotion_candidate() -> None:
    catalog = [_catalog_item(status="接続候補")]
    _, plan = build_plan(catalog, [_verification(result="failure")])

    assert plan.demotion_warnings == []


# --------------------------------------------------------------------------- #
# 検証結果なし / 日付正規化 / 非破壊
# --------------------------------------------------------------------------- #
def test_without_verification_result_leaves_record_unchanged() -> None:
    catalog = [_catalog_item(api_id="API-NONE", status="調査中")]
    updated, plan = build_plan(catalog, [])

    assert updated[0]["connection_status"] == "調査中"
    assert updated[0]["last_checked_at"] == "2026-06-18"
    assert plan.unchanged_no_result == ["API-NONE"]
    assert plan.checked_at_updates == []


def test_latest_result_wins_when_multiple_records_exist() -> None:
    catalog = [_catalog_item(status="接続候補")]
    records = [
        _verification(result="failure", verified_at="2026-09-01T00:00:00+00:00"),
        _verification(result="success", verified_at="2026-12-07T00:00:00+00:00"),
    ]
    updated, plan = build_plan(catalog, records)

    assert updated[0]["connection_status"] == "接続検証済"
    assert updated[0]["last_checked_at"] == "2026-12-07"


def test_utc_date_folds_timezone_offset_into_utc_day() -> None:
    # JST 12/08 07:00 は UTC では 12/07 22:00。
    assert utc_date("2026-12-08T07:00:00+09:00") == "2026-12-07"
    assert utc_date("2026-12-07T02:10:37+00:00") == "2026-12-07"
    # タイムゾーン無しは UTC とみなす。
    assert utc_date("2026-12-07T23:30:00") == "2026-12-07"


def test_build_plan_does_not_mutate_input_catalog() -> None:
    catalog = [_catalog_item(status="接続候補")]
    original = json.dumps(catalog, ensure_ascii=False, sort_keys=True)

    build_plan(catalog, [_verification(result="success")])

    assert json.dumps(catalog, ensure_ascii=False, sort_keys=True) == original


# --------------------------------------------------------------------------- #
# CLI: dry-run / --write
# --------------------------------------------------------------------------- #
def _write_fixture(tmp_path: Path) -> tuple[Path, Path]:
    catalog_path = tmp_path / "api_catalog.json"
    verification_path = tmp_path / "verification_results.json"
    catalog_path.write_text(
        json.dumps([_catalog_item(status="接続候補")], ensure_ascii=False),
        encoding="utf-8",
    )
    verification_path.write_text(
        json.dumps([_verification(result="success")], ensure_ascii=False),
        encoding="utf-8",
    )
    return catalog_path, verification_path


def test_dry_run_is_default_and_writes_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    catalog_path, verification_path = _write_fixture(tmp_path)
    before = catalog_path.read_text(encoding="utf-8")
    monkeypatch.setattr(reconcile, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(reconcile, "VERIFICATION_PATH", verification_path)

    exit_code = main([])

    assert exit_code == 0
    assert catalog_path.read_text(encoding="utf-8") == before
    stdout = capsys.readouterr().out
    assert "dry-run" in stdout
    assert "promotions" in stdout
    assert "no files written" in stdout


def test_write_persists_changes_and_second_run_is_idempotent(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    catalog_path, verification_path = _write_fixture(tmp_path)
    monkeypatch.setattr(reconcile, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(reconcile, "VERIFICATION_PATH", verification_path)

    assert main(["--write"]) == 0
    written = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert written[0]["connection_status"] == "接続検証済"
    assert written[0]["last_checked_at"] == "2026-12-07"

    capsys.readouterr()
    assert main(["--write"]) == 0
    second = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert second == written
    assert "last_checked_at updates: 0" in capsys.readouterr().out


def test_dry_run_and_write_are_mutually_exclusive(tmp_path: Path, monkeypatch) -> None:
    catalog_path, verification_path = _write_fixture(tmp_path)
    monkeypatch.setattr(reconcile, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(reconcile, "VERIFICATION_PATH", verification_path)

    with pytest.raises(SystemExit):
        main(["--dry-run", "--write"])


# --------------------------------------------------------------------------- #
# 実データの不変条件（H-10 の再発防止）
# --------------------------------------------------------------------------- #
def test_real_catalog_has_no_pending_promotion() -> None:
    """最新 success なのに 調査中/接続候補 のままのレコードが無いこと（H-10）。"""
    from scripts.catalog_utils import (
        latest_verification_by_api,
        load_catalog,
        load_verification_results,
    )

    catalog = load_catalog()
    latest = latest_verification_by_api(load_verification_results())
    pending = [
        item["id"]
        for item in catalog
        if latest.get(item["id"], {}).get("result") == "success"
        and item["connection_status"] in reconcile.PROMOTABLE_STATUSES
    ]

    assert pending == []
