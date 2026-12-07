# 本番リリース判定・リリースノート — 2026-12-07

> 👔 CTO全権委任セッション（Batch 1）。ステージング確認 → 本番構築の10ステップを実行した記録。
> 数値はすべて 2026-12-07 23:52 JST 時点の実測。

---

## 1. 判定（Go / No-Go）

| 判定 | 対象 | 条件 |
| --- | --- | --- |
| ✅ **Go** | Cloudflare Access 配下の本番運用（現行構成） | 下記 §7 の残リスクを許容できること |
| ⛔ **No-Go** | Access を外した完全公開 | §7 の 1〜3 が未解消のため不可 |

**結論**: 本番は「Access 保護付きの限定公開」として **Go**。稼働実体（Web/API/DB/Tunnel/監視/バックアップ）は健全で、
主要業務 Flow と RBAC は自動検証で回帰検出できる状態になった。完全公開は次バッチの条件達成後。

---

## 2. ステージング確認（作業前）

| 項目 | 確認結果 |
| --- | --- |
| Web UI `127.0.0.1:49231` | ✅ 200 |
| API `127.0.0.1:49232` | ⚠️ 503 degraded（DB接続先が停止した Neon を向いていた） |
| PostgreSQL `global_civil_api_catalog` | ✅ 50 entries / 30 verifications / alembic `20260906_08` |
| Cloudflare Tunnel `api.mirai-dx-platform.com` | ✅ active / Access 302 |
| CI（catalog / db-api / static-ui / fullstack） | ✅ 実装済み・PR #98 で green |
| DBバックアップ timer | ❌ unit はあるが **disabled** |
| 週次検証 PR | ❌ 2026-08-17〜12-07 の **17本** が未マージで滞留 |
| デプロイ手順 | ⚠️ 手順書依存（migration 適用が自動化されていない） |

→ 基盤は「ある程度整っている」が、本番稼働を妨げる P0/P1 が残存。以下を 1 バッチで解消した。

---

## 3. 実施内容（Batch 1 / 10ステップ）

| # | ステップ | 結果 | 証跡 |
| --- | --- | --- | --- |
| 1 | PR #98（P0/P1 hardening）の main 取込 | ✅ | `942e2e8` / CI 4ジョブ green |
| 2 | 時間依存で壊れるテスト2件の修正 | ✅ | 検証履歴の90日pruning / pg_dump bindir の暗黙PATHフォールバック |
| 3 | Issue #99: DB接続先をローカル PostgreSQL へ是正 | ✅ | `health=200 database=ok env=production` |
| 4 | 本番デプロイ自動化 | ✅ | `scripts/deploy_release.sh`（#117）/ migration・health・自動rollback |
| 5 | 週次検証 PR の滞留解消（履歴保全） | ✅ | #118（10週）+ #122（3週）= **履歴390件 / 2026-09-14〜12-07** |
| 6 | 主要業務 Flow の E2E 自動化 | ✅ | #123 / 異常系・Webhook・監査証跡まで（4 passed・再現性2回確認） |
| 7 | RBAC 全ロール×全エンドポイント検証 | ✅ | #123 / **201ケース**、401/403 を実測で固定 |
| 8 | 監視・アラート | ✅ | #120 / 5分timer・外形監視（Access 302を正常判定）・バックアップ失敗通知 |
| 9 | セキュリティ強化 | ✅ | #121 / XFF完全無視・CF信頼境界・`--no-proxy-headers`・loopback bind・secret scan |
| 10 | Go/No-Go 判定・リリースノート・手順更新 | ✅ | 本文書 + `docs/operations.md` 更新 |

### マージ済み PR

- #98 P0/P1 hardening（認証fail-closed / DB障害health / バックアップ）
- #117 デプロイ自動化
- #118 週次検証10週分の統合
- #120 監視・アラート基盤
- #121 クライアントIP信頼境界・loopback bind・secret scan
- #122 9月分履歴の回収
- #123 E2E拡張・RBACマトリクス

### 解消した滞留 PR

`#88 #89 #90 #97 #100 #102 #103 #106〜#115`（17本）を、履歴を失わない形で #118 / #122 に統合しクローズ。
**現在のオープン PR は 0 本**。

---

## 4. 本番の現在状態（実測）

### 4.1 サービス

| ユニット | 状態 |
| --- | --- |
| `global-civil-api-catalog-web.service` | ✅ active（`127.0.0.1:49231`、LAN直アクセス不可） |
| `global-civil-api-catalog-api.service` | ✅ active（`127.0.0.1:49232`、本番venv、`--no-proxy-headers`） |
| `gc-api-catalog-cloudflared.service` | ✅ active（`api.mirai-dx-platform.com`） |
| `global-civil-api-catalog-monitor.timer` | ✅ enabled / 5分間隔 |
| `global-civil-api-catalog-db-backup.timer` | ✅ enabled / 日次 03:40 JST |
| 公開URL | ✅ 302（Cloudflare Access） |

### 4.2 データ・スキーマ

- `catalog_entries` 50 / `verification_results` 30 / `entry_workflow` 50
- `verification_history.jsonl` **390件**（2026-09-14〜2026-12-07）
- `alembic current` = `20260906_08 (head)`

### 4.3 品質ゲート

| 項目 | 結果 |
| --- | --- |
| `pytest`（E2E除外） | **281 passed, 7 skipped, 12 deselected** |
| `ruff check .` | All checks passed |
| `mypy web scripts db` | 37 source files / no issues |
| `validate_catalog.py` | OK 50 records / 30 results / 0 warning |
| `pip-audit`（本番venv） | **No known vulnerabilities** |
| CI（全PR） | catalog / db-api / static-ui / fullstack = green |
| deploy script | schema head → restart → health OK → public 302 |

---

## 5. 本番に適用した設定（repo外）

| 対象 | 内容 |
| --- | --- |
| `~/.config/global-civil-api-catalog/local-db.conf` | `CATALOG_DATABASE_URL`（Unix socket）/ `CATALOG_ENV=production` / `CATALOG_TRUST_CLOUDFLARE=1` |
| `api.service.d/10-local-db.conf` | 上記 conf を後勝ちで読み込み（Neon から切替） |
| `api.service.d/20-venv.conf` | 本番venv + `--no-proxy-headers` |
| `web.service` | `--host 127.0.0.1` |
| `monitor.service/.timer`, `alert@.service` | 新規配置・timer enabled |
| `db-backup.service` | `OnFailure=` 追加（次回03:40から有効） |
| 本番venv | `~/.local/share/global-civil-api-catalog/venv`（`requirements-lock.txt`） |

> ⚠️ シークレットは repo に置いていない。DB は Unix socket の peer 認証（サービス実行ユーザー）で接続。

---

## 6. ロールバック

```bash
# 1) コードの自動ロールバック付きデプロイ（失敗時は直前 commit へ戻して再起動）
scripts/deploy_release.sh

# 2) 手動で戻す場合
git checkout <直前のtag/commit>
systemctl --user restart global-civil-api-catalog-web.service global-civil-api-catalog-api.service
```

- DB migration を含むリリースの downgrade は自動化していない（`alembic downgrade` を手動実行し、影響を確認する）。
- 設定のロールバック: `api.service.d/10-local-db.conf` を外して `daemon-reload` → 再起動。

---

## 7. 残リスクと次バッチ

### 7.1 完全公開（Access撤去）のブロッカー

| # | リスク | 対応 |
| --- | --- | --- |
| 1 | バックアップが同一ホスト内（ホスト障害で全損） | オフサイト退避 + RPO/RTO 決定 |
| 2 | アラート通知先が未設定（検知はするが通知しない） | `monitor.conf` に Webhook 設定 + フラップ抑制/復旧通知 |
| 3 | CI workflow の最小権限化・secret scan 配線が未適用 | Issue #119（ハーネスポリシー承認待ち） |

### 7.2 次バッチ候補（10ステップ）

1. バックアップのオフサイト退避（NAS/S3）と RPO/RTO の決定・復元訓練
2. 通知Webhook設定とフラップ抑制・復旧通知
3. CI workflow ハードニング（#119）※承認後
4. `CATALOG_COMMIT` をデプロイ時に埋め込み health の `commit=unknown` を解消
5. Entra ID OIDC の実ログイン検証（現在はローカル認証）
6. 負荷試験と SLO 定義（同時実行・レイテンシ・エラー率）
7. インシデント対応訓練（DB停止・Tunnel断・証明書失効）
8. データ品質: `last_checked_at` の更新と「検証成功済みなのに滞留」の解消
9. 監査ログへのクライアントIP記録（現状カラムなし）と保持方針
10. 監視unit自体の死活監視（dead man's switch）

---

## 8. 実測ログ

- デプロイ履歴: `~/.local/state/global-civil-api-catalog/deploys.log`
- 監視: `journalctl --user -t gcac-monitor`
- バックアップ: `journalctl --user -t gcac-db-backup`
- バックアップ実体: `~/backups/global-civil-api-catalog/`
