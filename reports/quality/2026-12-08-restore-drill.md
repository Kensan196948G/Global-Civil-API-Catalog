# 🧯 復元訓練の実測記録（2026-12-08 / Batch 3）

> 月次 `restore_drill` の初回実行で **スキーマドリフトを検出**し、是正後に成功した記録。
> 訓練が「形だけ」でないことを示す実例として残す。

## 1. 初回実行（06:57 JST）— 失敗を検出

```
[drill] 2/3 復元: gcac-20261207-213858.dump -> gcac_restore_drill
MISMATCH alembic_version  source=20261207_09 restored=20260906_08
ERROR: 件数不一致 1 件（検査 10 テーブル + alembic_version）
```

- **原因**: 最新 dump `gcac-20261207-213858.dump` は migration `20261207_09`（監査 client_ip）を
  適用する**直前**に取得したものだった。適用後に新しい dump を取っていなかった。
- **意味**: この状態で本番DBを失うと、復元後に migration をもう一度適用する必要がある。
  データは無事だが、RTO の見積もりに「migration 適用」を足さねばならない。
- **訓練の妥当性**: スクラッチDBへの復元・件数比較・alembic 比較がすべて機能し、
  ドリフトを正しく検出した（空振りではない）。

## 2. 是正

1. 本番DB（`20261207_09`）から **新しい dump を取得**
   `gcac-20261207-215902.dump`（11テーブル可読・sha256 取得）
2. オフサイト退避を再実行（sha256一致・`pg_restore --list` 成功）
3. 同じ訓練を再実行

## 3. 再実行（06:59 JST）— 成功

```
[drill] 3/3 テーブル件数を照合
  ok alembic_version  1
  ok audit_log        39
  ok catalog_entries  50
  ok entry_workflow   50
  ok local_users      1
  ok verification_results  30
  ok webhook_subscriptions 5
  ok alembic_version  20261207_09
[drill] OK: 復元訓練 成功 — tables=10 alembic=20261207_09 (all counts matched)
[drill] INFO: スクラッチDB gcac_restore_drill を削除しました
```

- 終了コード 0、スクラッチDBは自動削除。
- 本番DBへは `count(*)` と `alembic_version` の読み取りのみ。

## 4. 再発防止（運用ルール）

- **migration を含むデプロイの直後は、必ず新しい dump を取得する**。
  現在は `scripts/deploy_release.sh` が migration を適用するが、バックアップは自動では取らない。
- 暫定: 月次訓練の前に `python3 scripts/db_backup.py --keep 14` を実行する。
- 恒久: 次バッチで deploy スクリプトに「migration 適用後バックアップ」を組み込む
  （失敗時はデプロイを失敗扱いにせず、警告と通知に留める）。
- 月次訓練は `global-civil-api-catalog-restore-drill.timer`（毎月1日 04:30 JST）で自動化済み。
