# バックアップ・復旧手順

対象: PostgreSQL（業務データ正本）＋ `data/*.json`（台帳スナップショット）＋ Git（ソース・文書正本）

> **2026-09-13 更新（CTO総合評価での実測に基づく）**
> 本文書は以前「Neon 自動バックアップ（PITR）」を前提としていたが、実測の結果:
> - 本番 origin の DB は **ローカル PostgreSQL 16.14**（127.0.0.1:5432 / `global_civil_api_catalog`）である。
> - 一方 `~/.config/global-civil-api-catalog/api.env` の `CATALOG_DATABASE_URL` は
>   **Neon（ep-spring-dust-aw25w51h…/neondb）を指したままで、認証に失敗していた**
>   （`password authentication failed for user 'neondb_owner'`）。
>   つまり **api_v1 の書込層は稼働しておらず、PITR も存在しない**。
> - その状態で pg_dump を定期実行する機構が**存在しなかった**（`backups/` 無し・unit 無し・timer 無し）。
>
> 本版では (1) 事実に合わせて記述を修正し、(2) 日次バックアップの自動化を追加し、
> (3) 復元を実測した手順のみを掲載する。
>
> **2026-12-07 更新（Batch 1 / PR #98・#120・#121）**
> - DB 接続先は **ローカル PostgreSQL（Unix socket peer 認証）へ是正済み**。API health は `ok`。
> - `global-civil-api-catalog-db-backup.timer` は **enabled**。初回実行で
>   `gcac-20261207-142505.dump` を取得し、`pg_restore` で 11 テーブルの可読性を実測確認した。
> - バックアップ失敗時は `OnFailure=global-civil-api-catalog-alert@%N.service` により通知経路へ入る
>   （通知先未設定なら静かにスキップ）。
>
> **2026-12-07 更新（Batch 2 / task-5: オフサイト退避・RPO/RTO・復元訓練）**
> - **オフサイト退避を実装**。`scripts/backup_offsite.sh` が日次 04:10 JST に
>   最新 dump を別物理ディスク `/dev/sda1`（`/mnt/storage/backups-staging`）へ
>   rsync し、**転送先から読み戻した sha256 の一致**と `pg_restore --list` の
>   成功を確認する。実測: `gcac-20261207-142505.dump`（32,723 bytes /
>   sha256 `27aff978…fab824`）を転送し、11 テーブル可読を確認（転送先 10 世代）。
> - **RPO=24h / RTO=2h（目標）** を定義（§1.1）。
> - **復元訓練を自動化**（`scripts/restore_drill.sh`）し、同日 1 回実行。
>   スクラッチDB `gcac_restore_drill` へ復元し、public 10 テーブル + `alembic_version`
>   の全件一致を確認（§3.3）。本番DBは `count(*)` の読み取りのみ。
> - 同一ホスト障害の弱点は「別ディスク」で緩和したが、**クラウド退避は Lead 承認待ち**
>   （§5）。

## 1. バックアップ構成

| 層 | 媒体 | 頻度 | 保持 | 実装 |
|---|---|---|---|---|
| DB データ（一次） | `scripts/db_backup.py` → `pg_dump --format=custom` | 日次 03:40 JST | 14世代 | `global-civil-api-catalog-db-backup.timer` |
| **DB データ（オフサイト）** | **別物理ディスク `/dev/sda1`**（既定）。rclone でクラウドへ変更可 | **日次 04:10 JST** | 転送元と同数（削除なし） | `global-civil-api-catalog-offsite-backup.timer` |
| 台帳 JSON スナップショット | Git（`data/`・`export/`） | 週次検証 workflow で PR 化 | Git 履歴に準ずる | `.github/workflows/scheduled-verify.yml` |
| JSON＋成果物のコピー | `scripts/backup_catalog.py` | 任意 | 任意 | 手動実行 |
| ソース・文書・設定 | Git/GitHub | コミット時 | リポジトリ | — |

保存先の既定: `~/backups/global-civil-api-catalog/gcac-<UTC時刻>.dump`（＋ `.sha256`）
変更する場合: `CATALOG_BACKUP_DIR` または `--dest`。
オフサイト転送先の既定: `local:/mnt/storage/backups-staging/global-civil-api-catalog`
変更する場合: `CATALOG_OFFSITE_TARGET`（§2.4）。

### 1.1 RPO / RTO（目標）

| 指標 | 目標 | 根拠・実測 |
|---|---|---|
| **RPO（目標復旧時点）** | **24 時間** | 一次バックアップが日次 03:40、オフサイトが 04:10。最大 24 時間分の書込を失う |
| **RTO（目標復旧時間）** | **2 時間** | 最新 dump の復元訓練は**数十秒**（10 テーブル / 数万行）。DB 再作成・接続切替・検証を含めても 2 時間以内を目標とする |
| オフサイト検知 | 日次 1 回 | 転送失敗は `OnFailure=` で通知（通知先設定時） |
| 復元訓練 | 月 1 回（§6） | 自動化済み。件数不一致は exit 1 |

## 2. DB 論理バックアップ

### 2.1 自動実行（systemd user unit）

```bash
# 登録（未登録の場合のみ）
bash deploy/install-systemd-units.sh

# 状態確認
bash deploy/install-systemd-units.sh --status
systemctl --user list-timers --all | grep db-backup

# 手動で今すぐ1回実行
systemctl --user start global-civil-api-catalog-db-backup.service
systemctl --user show -p Result --value global-civil-api-catalog-db-backup.service   # success
journalctl --user -u global-civil-api-catalog-db-backup.service -n 20 --no-pager
```

接続は **Unix ソケットの peer 認証**（`--host /var/run/postgresql`）を使う。
パスワードを引数・環境変数・ログのどこにも出さないためである。

### 2.2 手動実行

```bash
python3 scripts/db_backup.py --keep 14
python3 scripts/db_backup.py --dry-run          # 実行内容のみ確認
python3 scripts/db_backup.py --dest /mnt/nas/gcac-backup --keep 30
```

### 2.3 pg_dump / pg_restore のバージョン固定（再発防止・重要）

本ホストには PostgreSQL 16 / 17 / 18 のクライアントが混在しており、PATH 依存では
**「バックアップは取れるが復元できない」**状態になる。2026-09-13 に実測した2つの障害:

| 事象 | 症状 |
|---|---|
| `pg_dump`=17（`/usr/local/bin`）・`pg_restore`=16（`/usr/bin`）のメジャー不一致 | `pg_restore: ファイルヘッダ内のバージョン(1.16)はサポートされていません` |
| `pg_dump`=18 で取得し、サーバ 16.14 へ復元 | `unrecognized configuration parameter "transaction_timeout"`（dump に `SET transaction_timeout = 0;` が埋め込まれる） |

したがって **dump と restore は (a) 相互に同一メジャー、(b) サーバ以下** を満たす必要がある。
`scripts/db_backup.py` は既定で `/usr/lib/postgresql/16/bin` の組を使う。
サーバをメジャーアップグレードしたら `CATALOG_PG_BINDIR` を合わせること。

### 2.4 オフサイト退避（別障害ドメイン）

`scripts/backup_offsite.sh` は、最新の dump を「別の障害ドメイン」へコピーする。
同一ホスト内の一次バックアップだけでは、ホスト障害でバックアップごと失われる。

```bash
# 計画確認（転送しない・リモートにも触らない）
./scripts/backup_offsite.sh --dry-run

# 実行（既定: 別物理ディスク /dev/sda1）
./scripts/backup_offsite.sh

# 明示的に転送先を指定
CATALOG_OFFSITE_TARGET=local:/mnt/storage/backups-staging/global-civil-api-catalog \
  ./scripts/backup_offsite.sh
```

| 項目 | 内容 |
|---|---|
| 転送方式 | `local:/abs/path` → `rsync -a`（削除なしの追加コピー） / `rclone:<remote>:<path>` → `rclone copy` |
| 検証 | (1) ソースの `.sha256` sidecar と実ファイルを突合 (2) 転送先から読み戻して sha256 を再計算 (3) 転送先 dump に `pg_restore --list` |
| 失敗時 | exit 1。systemd unit 経由なら `OnFailure=global-civil-api-catalog-alert@%N.service` が Webhook 通知（未設定なら静かにスキップ） |
| 終了コード | 0=成功 / 1=転送・検証失敗 / 2=設定エラー（scheme 不正・転送先未設定） |
| 保持 | 転送先の削除は行わない（転送元にある dump を追加するだけ） |

**2026-12-07 実測（このホスト）**:

```text
source : ~/backups/global-civil-api-catalog/gcac-20261207-142505.dump (32,723 bytes)
target : local:/mnt/storage/backups-staging/global-civil-api-catalog
sha256 : 27aff97810fc29bd37015c3cae36a7fc7b9bc140a12a4b9afc6b8b01dafab824（一致）
archive: 11 table data entr(ies) readable (pg_restore --list)
転送先: 10 世代 / 364 KiB（2026-12-07 00:04 JST 時点）
```

#### クラウド退避の選択肢（書込は Lead 承認後）

ホストの rclone remote は以下（2026-12-07 実測）。

| remote | 状態 | 用途 |
|---|---|---|
| `minio:` | `rsp-audit` bucket のみ可視 | 監査データ用。GCAC の書込先として使えるか要確認 |
| `r2:` | `AccessDenied`（list 不可） | Cloudflare R2。トークン権限の付与が必要 |
| `storage:` | ローカル | オフサイトにならない（同一ホスト） |

`~/.config/global-civil-api-catalog/offsite-backup.conf` の
`CATALOG_OFFSITE_TARGET` を `rclone:<remote>:<path>` に変えるだけで切り替えられる
（`deploy/offsite-backup.conf.example` 参照）。**クラウドへの書込は Lead 承認まで
行わない**（既定は local のまま）。

## 3. リストア手順（実測済み）

### 3.1 検証用DBへの復元（推奨・非破壊）

```bash
# 1) scratch DB を作る
createdb -h /var/run/postgresql gcac_restore_verify

# 2) 復元（取得時と同一メジャーの pg_restore を使う）
DUMP=$(ls -t ~/backups/global-civil-api-catalog/*.dump | head -1)
/usr/lib/postgresql/16/bin/pg_restore --no-owner --no-privileges \
  --dbname gcac_restore_verify "$DUMP"

# 3) 件数を突き合わせる
for t in catalog_entries verification_results audit_log entry_workflow \
         local_users webhook_subscriptions catalog_entry_versions; do
  echo "$t src=$(psql -h /var/run/postgresql -d global_civil_api_catalog -tAc "select count(*) from $t") \
restored=$(psql -h /var/run/postgresql -d gcac_restore_verify -tAc "select count(*) from $t")"
done

# 4) 後始末
dropdb -h /var/run/postgresql gcac_restore_verify
```

**2026-09-13 の実測結果（この手順で確認済み）**: 全10テーブルで件数一致
（catalog_entries 50 / verification_results 30 / audit_log 32 / entry_workflow 50 /
local_users 1 / webhook_subscriptions 4）、`catalog_entries` の ID 集合 md5 も一致。

### 3.2 本番DBへの復元（破壊的操作）

```bash
pg_restore --clean --if-exists --no-owner --no-privileges \
  --dbname global_civil_api_catalog "$DUMP"
```

※ 本番 DB へのリストアは破壊的操作。必ず Approval PR（対象・影響・backup・
rollback・検証方法を明記）の承認後に、**事前に §3.1 で復元テスト済みの手順のみ**
実行する。

### 3.3 復元訓練の自動化（`scripts/restore_drill.sh`）

月 1 回の非破壊訓練を 1 コマンド化したもの。最新 dump を**専用のスクラッチDB**
へ復元し、本番DB（読み取りのみ）と件数を突き合わせる。

```bash
# 計画確認（DBは作成しない）
./scripts/restore_drill.sh --dry-run

# 実行（成功時はスクラッチDBを削除）
./scripts/restore_drill.sh

# 調査用に残す / 明示 dump を指定
./scripts/restore_drill.sh --keep
./scripts/restore_drill.sh --dump ~/backups/global-civil-api-catalog/gcac-20261207-142505.dump
```

| 安全弁 | 内容 |
|---|---|
| DB名 | `gcac_restore` で始まる名前のみ許可（誤爆防止）。本番DB名と同一なら exit 2 |
| 本番DB | `count(*)` と `alembic_version` の読み取りのみ。書込まない |
| 比較対象 | public 全テーブル（`spatial_ref_sys` を除く）+ `alembic_version` |
| 失敗時 | exit 1。スクラッチDBは調査用に残す（成功時のみ自動削除） |

**2026-12-07 実測（このホスト）**: `gcac-20261207-142505.dump` →
`gcac_restore_drill` へ復元し、10 テーブルすべて件数一致。

```text
ok alembic_version 1 / audit_log 39 / auth_requests 0 / catalog_entries 50
ok catalog_entry_versions 0 / entry_workflow 50 / local_users 1 / sessions 0
ok verification_results 30 / webhook_subscriptions 5
ok alembic_version 20260906_08
OK: 復元訓練 成功 — tables=10 alembic=20260906_08 (all counts matched)
```

## 4. 復旧シナリオ

| シナリオ | 復旧手段 | 確認事項 |
|---|---|---|
| エントリ誤更新 | `POST /api/v1/entries/{id}/restore`（版スナップショットから復元・監査記録付き） | 復元後は draft 状態 → 承認フローで再公開 |
| エントリ誤削除 | 同上（論理削除から復活） | deleted_at が解除され draft に戻る |
| DB 全体消失 | §3.1 で検証した dump を新規DBへ復元 → `alembic upgrade head` | 件数一致を確認後、接続先を切替 |
| スキーマのみ破損 | `alembic upgrade head`（履歴は `alembic_version` で管理） | `alembic current` が head と一致 |
| JSON 台帳破損 | Git 履歴から `data/api_catalog.json` を復元 → `python scripts/migrate_json_to_db.py --verify-only` | DB と JSON の round-trip 一致 |
| アプリ障害 | `git checkout <直前 tag>` → `systemctl --user restart ...`（docs/operations.md 参照） | `python3 scripts/health_check.py` が `HEALTH: OK` |

## 5. 残課題（未解決・要判断）

1. **クラウド退避は未承認**。既定は別物理ディスク（`/dev/sda1`）で、同一ホスト
   障害には強いが、ホスト消失・拠点災害には弱い。`rclone r2:` は `AccessDenied`、
   `minio:` は `rsp-audit` bucket のみ可視のため、**書込先の決定と Lead 承認**が
   必要（承認後は `offsite-backup.conf` の1行変更で切替可能。§2.4）。
2. **オフサイト側の世代管理・容量監視は未実装**。現状は転送元の dump を追加
   コピーするのみで、転送先の削除・保持ポリシーは無い。`/mnt/storage` は
   2026-12-07 時点で 66% 使用（9.1T 中 6.0T）。容量監視は別途追加する。
3. **本番DBへの破壊的リストア訓練は未実施**。§3.1 / §3.3 の非破壊訓練のみで、
   本番DBへの `pg_restore --clean` は Approval PR（対象・影響・backup・rollback・
   検証方法）の承認後に限る。
4. **通知先が未設定**（`CATALOG_ALERT_WEBHOOK_URL`）。設定されるまで、オフサイト
   失敗は journal と systemd の failed 状態でしか分からない。

## 6. 定期訓練

- **月次（自動）**: `global-civil-api-catalog-restore-drill.timer` が毎月1日 04:30 JST に
  `scripts/restore_drill.sh` を実行する（2026-12-08 追加 / Batch 3）。本番DBは `count(*)` の
  読み取りのみで、成功時はスクラッチDBを自動削除、失敗時は調査用に残して `OnFailure=` で通知する。
  結果は `journalctl --user -t gcac-restore-drill` で確認できる。
- **手動での再実行**: `bash scripts/restore_drill.sh`（`--dry-run` / `--keep` あり）。
  結果は Issue か `reports/quality/` に残す。
- 四半期1回: 誤削除 → 版復元 → 承認フローの通し確認。
- バックアップ・オフサイト・復元訓練の失敗通知が実際に届くことを四半期に1回確認する
  （Webhook 未設定なら設定を検討）。
- 復旧訓練の結果は `reports/quality/` または Issue に記録し、手順の陳腐化を防ぐ。
