# 🎯 サービスレベル目標（SLO）

本ドキュメントは Global Civil API Catalog（Web UI / api_v1 / 台帳データ）の
**サービスレベル指標（SLI）と目標（SLO）**、測定方法、未達時の対応を定義する。
可用性・性能の「受け入れ基準」はここを正本とし、負荷試験
（`scripts/load_test.py`）と外形監視（`scripts/monitor_health.py`）が同じ基準を参照する。

- 制定: 2026-12-08（Batch 2 QA）
- 対象: 本番 `https://api.mirai-dx-platform.com`（Cloudflare Tunnel + Access 経由）および
  デモスタック（`http://127.0.0.1:49331` / `49332`）
- 関連: [運用メモ](operations.md) / [監視](monitoring.md) / [バックアップ・復旧](backup-restore.md) /
  [接続検証計画](verification-plan.md)

## 1. 📏 SLO 一覧

| # | SLI | 目標（SLO） | 測定対象 | 測定方法 |
| - | --- | --- | --- | --- |
| 1 | 可用性（月次） | **99.5% / 月** | 公開エンドポイント + ローカル health | `monitor_health.py` の 5 分間隔外形監視 |
| 2 | 読み取りレイテンシ | **p95 ≤ 300ms** | 台帳 GET（`/api/catalog` 等） | `load_test.py`（負荷試験）＋外形監視の応答時間 |
| 3 | エラー率 | **< 1%**（月次） | 全 GET リクエスト | 外形監視 + 負荷試験の 5xx/トランスポートエラー率 |
| 4 | RPO（目標復旧時点） | **24 時間** | DB（`catalog_entries` / 検証結果） | 日次バックアップ（毎日 03:40 JST・14世代） |
| 5 | RTO（目標復旧時間） | **2 時間** | 本番サービス全体 | バックアップからの復元手順（`docs/backup-restore.md` §4） |

### 1.1 可用性 99.5% / 月 の意味

- 月あたり許容ダウンタイムは **約 3 時間 39 分**（30日 = 43,200 分 × 0.5%）。
- 外形監視は 5 分間隔のため、**検知は最大 5 分 + 通知遅延**。検知遅れは
  ダウンタイム計上に含めず、`monitor_health.py` の「FAIL を返した時刻」を起点に数える。
- Cloudflare Access の認証画面（302）はオリジン生存を示す正常応答として扱い、
  ダウンタイムに計上しない（`monitor_health.PUBLIC_REACHABLE` の定義どおり）。

### 1.2 読み取り p95 ≤ 300ms の範囲

- 対象は **認証不要の読み取り GET**（`/api/catalog` / `/api/metadata` / `/api/health`、
  および api_v1 の `GET /api/v1/entries` の読み取り）。
- サーバー側の処理時間を対象とし、クライアント回線・Cloudflare エッジの
  ネットワーク遅延は除外する（外形監視の応答時間は参考値）。
- 書込系（登録・承認・ライフサイクル変更）は対象外。別途 p95 1,000ms を目標とする
  （本 SLO の対象外だが、逸脱が続く場合は性能課題として起票する）。

### 1.3 RPO 24h / RTO 2h の根拠

- **RPO 24h**: `global-civil-api-catalog-db-backup.timer` が毎日 03:40 JST に
  `pg_dump --format=custom` を実行し、14 世代を保持する。最悪ケースの損失は
  「前回バックアップ以降の 24 時間弱」。
- **RTO 2h**: `docs/backup-restore.md` §4 の復旧手順（dump 取得 → 検証 → 復元 →
  health 確認）を、訓練で 2 時間以内に完了できることを目標とする。
  **この目標値は 2026-12-08 に本 SLO で制定**したもので、実測での検証は
  次回の復旧訓練で行う（未検証であることを明記）。
- オフサイト退避は未実装（`docs/backup-restore.md` §1 の残課題）。同一ホスト障害では
  RPO/RTO を満たせないため、**完全公開の前提条件として別途対応が必要**。

## 2. 🧪 測定方法

### 2.1 可用性・エラー率（外形監視）

```bash
# ローカル health + 公開URL。異常時は CATALOG_ALERT_WEBHOOK_URL へ通知（exit 1）
python scripts/monitor_health.py --json
python scripts/monitor_health.py --local-url http://127.0.0.1:49332 --no-public
```

- 5 分間隔（`deploy/global-civil-api-catalog-monitor.timer`: `OnCalendar=*:0/5`）。
- 月次可用性 = `OK だった観測回数 / 全観測回数`。`DEGRADED`（503 / DB 不可）は
  可用性の**分母に含め、成功に数えない**（部分障害として扱う）。
- 計測除外: 計画メンテナンス（事前告知した時間帯）と、監視ホスト自体の停止。
  除外した場合は月次レポートに明記する。

### 2.2 負荷試験（性能）

```bash
# デモスタックで 10 同時 × 30 秒（既定）
python scripts/load_test.py --concurrency 10 --duration 30 \
    --json-out reports/quality/load-test.json --md-out reports/quality/load-test.md

# 本番スモーク（--allow-production 明示時のみ・最大 5 同時 / 10 秒）
python scripts/load_test.py --base-url https://api.mirai-dx-platform.com \
    --allow-production --concurrency 5 --duration 10
```

- 送信は **GET のみ**。書込・削除・状態変更は行わない。
- 安全弁: `--allow-production` が無い場合、**非ループバック URL へは接続しない**
  （同時数 10 まで）。`--allow-production` 時も `--base-url` 明示・5 同時・10 秒以内のみ。
- 結果は JSON（生データ）と Markdown（サマリ + SLO 判定）で保存する。
- ウォームアップ区間（既定 2 秒）は測定から除外する。
- レイテンシ統計は **成功レスポンスのみ**を対象とし、エラー率は全リクエストで数える。

### 2.3 月次の判定

- 可用性・エラー率は監視ログから月次で集計し、SLO と比較する。
- p95 は月 1 回以上の負荷試験（デモ）と、外形監視の応答時間（本番）で確認する。
- RPO/RTO はバックアップの成功記録と、復旧訓練の実測時間で確認する。

## 3. 🚨 未達時の対応（エラーバジェット）

| 状態 | 条件 | 対応 |
| --- | --- | --- |
| 正常 | SLO 達成 | 通常運用。月次で傾向を確認 |
| 注意 | エラーバジェットの 50% を消費 | 原因の特定を開始。次回リリースで改善項目を立てる |
| 超過 | エラーバジェットの 100% を消費 | 新機能のリリースを保留し、信頼性改善を優先。変更凍結を検討 |
| 重大 | 可用性 99.0% 未満 / p95 1,000ms 超が継続 | インシデント対応（検知 → 通知 → 復旧）。`docs/operations.md` の障害訓練手順に従う |

- 単発の失敗は SLO 未達としない（監視の一時的な失敗・再試行で回復する場合）。
  同一原因で 3 観測以上連続して失敗した場合にインシデントとして扱う。
- 未達が続く場合は、SLO を黙って緩めない。**原因・影響・緩和策を記録した上で**
  このドキュメントを更新し、レビューを受ける。

## 4. 📊 2026-12-08 時点の実測

デモスタック（`web 49331` / `api 49332` / echo `49339`、PostGIS 14-3.4、
Python 3.12.3、16 コア）に対する 10 同時 × 30 秒の負荷試験:

| 指標 | 実測 | SLO | 判定 |
| --- | --- | --- | --- |
| 総リクエスト | 42,031 | - | - |
| エラー率 | 0.00% | < 1% | ✅ PASS |
| RPS | 1,377 | - | - |
| p50 / p95 / p99 | 4.87 / **7.34** / 9.64 ms | p95 ≤ 300ms | ✅ PASS |
| 最大応答時間 | 2,086.75 ms（42,031 件中の 1 件） | - | ⚠️ 外れ値（下記） |

- 詳細: [`reports/quality/2026-12-08-load-test.md`](../reports/quality/2026-12-08-load-test.md)
- ⚠️ この実測は**ループバックの合成負荷**であり、TLS・Cloudflare・本番DBを含まない。
  本番の性能保証ではなく、**ハーネスの妥当性とローカル処理の余力**を示すもの。
- ⚠️ 最大 2,086ms の外れ値が 1 件ある（p99 は 9.64ms）。GC や OS スケジューリングの
  一時的な停止と推定。再現する場合は p99 の悪化として監視する。
