# 四半期運用レビュー — チェックリスト

> 対象: Global Civil API Catalog 本番（Cloudflare Access 配下）。
> 目的: SLO・バックアップ・セキュリティ・アクセス権の実効性を、四半期ごとに証跡付きで確認する。
> 実施者はIT/DX担当。結果は Issue または `reports/quality/` に記録し、未達項目は翌四半期の計画に入れる。

## 1. 🎯 SLO・可用性

- [ ] 月次可用性が **99.5%** 以上（`monitor_health.py` の5分間隔ログから月次集計）
- [ ] 読み取り p95 が **300ms** 以下（`scripts/load_test.py` の四半期測定 + 外形監視の応答時間）
- [ ] エラー率が **1%** 未満（外形監視・負荷試験の5xx/トランスポートエラー）
- [ ] インシデント記録の件数・復旧時間（MTTR）をレビューした
- [ ] `docs/slo.md` の定義と実測方法が現実と一致している

## 2. 🗄️ バックアップ・復旧

- [ ] 日次バックアップが全実行成功（`journalctl --user -t gcac-db-backup`）
- [ ] オフサイト退避が全実行成功（`journalctl --user -t gcac-offsite-backup`）
- [ ] 月次復元訓練が成功（`journalctl --user -t gcac-restore-drill`）
- [ ] 転送先の空き容量が50%以上（`/mnt/storage`）
- [ ] RPO 24h / RTO 2h の目標に対して、実測復旧時間を更新した
- [ ] 復元に使う手順書（`docs/backup-restore.md`）を実際に辿って陳腐化がないことを確認した

## 3. 🔒 セキュリティ

- [ ] `pip-audit` が0件（本番venv）
- [ ] `scripts/scan_secrets.py` が0件
- [ ] 認証モード（local / OIDC）と Access ポリシーを確認した
- [ ] 管理者・編集者・閲覧者の実アカウント棚卸し（退職者・異動者の削除）
- [ ] 監査ログの保持超過件数を確認（`python3 scripts/audit_retention.py`）
- [ ] 依存更新（Dependabot/renovate）の滞留件数を確認した

## 4. ⚙️ 運用手順・監視

- [ ] `monitor.timer` / `watchdog.timer` / バックアップ系 timer がすべて enabled
- [ ] 通知Webhookが設定され、テスト通知が届く
- [ ] `scripts/deploy_release.sh --dry-run` が通る（手順のドリフト検知）
- [ ] `alembic current` が head と一致
- [ ] `git status` が clean（本番ツリーに未コミット変更がない）
- [ ] Cloudflare Tunnel 証明書・Access 証明書の期限を確認した

## 5. 📊 データ品質

- [ ] `python3 scripts/validate_catalog.py` が0 warning
- [ ] 未検証レコードのトリアージ（`scripts/triage_unverified.py`）を確認し、次アクションを更新した
- [ ] `last_checked_at` が90日以上前のレコードを洗い出した
- [ ] 検証失敗が継続しているAPIの扱い（保留/代替）を判断した

## 6. 📝 記録

- [ ] レビュー結果を Issue に記録（未達・改善・決定事項）
- [ ] `state.json` の `pending_human_decision` を更新
- [ ] 次四半期の改善項目を3〜5件に絞って起票
