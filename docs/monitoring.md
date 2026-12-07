# 監視・障害対応

最終更新: 2026-12-07（task-3: 監視・アラート実装 / task-6: 遷移通知・watchdog）

## 1. 監視対象と確認方法

| 対象 | 手段 | 正常条件 |
|---|---|---|
| Web UI プロセス | `systemctl --user status global-civil-api-catalog-web.service` | active (running)、Restart 回数が増えていない |
| API v1 プロセス | `systemctl --user status global-civil-api-catalog-api.service` | active (running) |
| Cloudflare Tunnel | `systemctl --user status gc-api-catalog-cloudflared.service` / `cloudflared tunnel info <ID>` | active、connector 接続あり |
| Web UI ヘルス | `curl http://127.0.0.1:49231/api/health` | `{"status":"ok"}` |
| API/DB ヘルス | `python scripts/health_check.py http://127.0.0.1:49231` | 出力末尾が `HEALTH: OK`（Web+API+DB の一括確認） |
| **ローカル+/公開の定期監視** | `systemctl --user status global-civil-api-catalog-monitor.timer` / `python3 scripts/monitor_health.py --json` | timer が `waiting`、手動実行の exit code が 0 |
| **監視の通知設定** | `test -f ~/.config/global-civil-api-catalog/monitor.conf && stat -c '%a' <同ファイル>` | 存在し `600`（未設定でも監視は動くが通知は飛ばない） |
| **監視の状態（遷移判定）** | `cat ~/.local/state/global-civil-api-catalog/monitor-state.json` | `last_run_at` が更新され続け、`last_status` が現在の判定と一致 |
| **監視の死活（watchdog）** | `systemctl --user status global-civil-api-catalog-watchdog.timer` / `python3 scripts/check_monitor_heartbeat.py --json` | timer が `waiting`、heartbeat が 900 秒以内（exit 0） |
| 外部公開 | `curl -s -o /dev/null -w '%{http_code}' https://api.mirai-dx-platform.com/` | 302（Access ログインへリダイレクト） |
| **DBバックアップ失敗** | `systemctl --user status global-civil-api-catalog-db-backup.service` / `journalctl --user -u global-civil-api-catalog-db-backup` | `inactive (dead)`（oneshot 正常終了）かつ最新 dump が `~/backups/global-civil-api-catalog/` にある |
| 週次検証 | GitHub Actions `scheduled-verify`（毎週月曜 02:00 UTC） | 検証 PR が作成される |
| 台帳データ鮮度 | `python scripts/validate_catalog.py` | WARNING が無い（180日超の未確認データ無し） |
| Webhook 配信 | API v1 の Webhook 管理画面（`last_delivery_status` / `failure_count`） | 直近配信が HTTP 2xx または未設定。`failure_count` 増加時は宛先URL・署名を確認 |
| E2E 回帰 | GitHub Actions `e2e`（Playwright: 静的UI + フルスタック承認フロー） | PR/merge で成功 |

## 2. ログ確認

```bash
# 既存サービス
journalctl --user -u global-civil-api-catalog-web -n 100 --no-pager
journalctl --user -u global-civil-api-catalog-api -n 100 --no-pager
journalctl --user -u gc-api-catalog-cloudflared -n 100 --no-pager

# 監視（5分ごと）と通知（OnFailure 経由）
journalctl --user -u global-civil-api-catalog-monitor -n 100 --no-pager
journalctl --user -t gcac-monitor -n 100 --no-pager      # SyslogIdentifier で横断検索
journalctl --user -t gcac-alert -n 100 --no-pager        # バックアップ失敗通知など
journalctl --user -u global-civil-api-catalog-db-backup -n 100 --no-pager
```

アクセスログ（Cloudflare）: ダッシュボード → Analytics / HTTP Requests または Access ログで確認。

## 3. アラート通知（2026-12-07 実装 / task-6 で遷移通知と watchdog を追加）

### 3.1 通知経路

異常は次の3経路で Slack / Teams 互換 Webhook へ届く。送信はすべて
`scripts/monitor_health.py` の `send_alert()` が担当する（秘密は repo 外）。

```
[経路1: 5分間隔の外形監視（状態遷移時のみ通知）]
 global-civil-api-catalog-monitor.timer  (5分ごと / Persistent)
   └─ global-civil-api-catalog-monitor.service
        └─ python3 scripts/monitor_health.py
             ├─ ローカル http://127.0.0.1:49232/api/v1/health
             ├─ 公開   https://api.mirai-dx-platform.com/
             ├─ 状態ファイル ~/.local/state/global-civil-api-catalog/monitor-state.json
             │    └─ last_run_at / last_ok_at / last_status / transition
             └─ OK→異常（INCIDENT）/ 異常→OK（RECOVERY）/ 重大度変化（CHANGE）のみ POST

[経路2: unit 失敗（バックアップ等）]
 db-backup / offsite-backup.service が failed
   └─ OnFailure=global-civil-api-catalog-alert@%N.service
        └─ python3 scripts/monitor_health.py --notify-unit-failure <unit名>
             └─ Webhook へ POST {"text": ...}

[経路3: 監視自体の停止（dead man's switch）]
 global-civil-api-catalog-watchdog.timer  (15分ごと)
   └─ global-civil-api-catalog-watchdog.service
        └─ python3 scripts/check_monitor_heartbeat.py --max-age 900
             ├─ last_run_at が 15 分以上古い → Webhook へ POST
             └─ Webhook 未設定なら exit 0 + journal 警告
```

`monitor.service` と `watchdog.service` には `OnFailure=` を付けていない。
監視の「劣化」と heartbeat 失効は exit 1 という**正常なシグナル**であり、
付けるとスクリプト内通知との二重通知になるため。unit 自体の異常終了は
journal と `systemctl --user status` の failed 表示で検知する。

### 3.2 判定しきい値

`scripts/monitor_health.py` の判定は次のとおり（exit code は 0=正常 / 1=要確認）。

| チェック | 条件 | 判定 | 通知 |
|---|---|---|---|
| ローカル API | HTTP 200 かつ `status=ok` かつ `database=ok` | `OK` | しない |
| ローカル API | 応答あり・`database != ok`（例: 503 degraded / unavailable） | `DEGRADED`（プロセスは稼働、DB層が異常） | 遷移時のみ（INCIDENT / CHANGE） |
| ローカル API | 接続拒否・タイムアウト・DNS 失敗（応答なし） | `FAIL`（プロセス停止/ネットワーク断） | 遷移時のみ（INCIDENT / CHANGE） |
| 公開URL | 200 / 301 / 302 / 401 / 403 | `OK`（302 は Cloudflare Access のログインリダイレクト＝正常） | 復旧時のみ（RECOVERY） |
| 公開URL | 5xx | `FAIL`（エッジ到達後の異常） | 遷移時のみ（INCIDENT / CHANGE） |
| 公開URL | 接続失敗・タイムアウト | `FAIL` | 遷移時のみ（INCIDENT / CHANGE） |
| 公開URL | 上記以外の 4xx（404 / 429 等） | `DEGRADED`（エッジ到達済み・経路/設定の確認要） | 遷移時のみ（INCIDENT / CHANGE） |
| バックアップ | `db_backup.py` が非 0 終了 → unit failed | `ALERT` | する（経路2） |
| 監視死活 | `last_run_at` が 15 分超 | `STALE`（exit 1） | する（経路3。Webhook 未設定なら警告のみ） |

しきい値・URL・タイムアウトは CLI 引数で変更できる（既定値）:

```bash
python3 scripts/monitor_health.py \
  --local-url http://127.0.0.1:49232 \
  --public-url https://api.mirai-dx-platform.com \
  --timeout 10
```

* 通知は**状態遷移時のみ**。同一状態が続く間（5分ごとの再実行）は通知しない。
  初回実行が異常なら INCIDENT として1回通知する。`--json` の `transition` に
  `{from, to, kind, at}`（復旧時は `duration_sec`）が入る。
* 状態ファイルが無い/壊れている場合は「初回」として扱う（1回通知される）。
* 通知の抑制は**状態ファイルに依存**する。`--dry-run` は状態を更新しないため、
  手動確認が heartbeat を偽装したり抑制を進めたりしない。
* 公開URLは「Cloudflare Access が 302 を返す」ことを正常と定義している。
  Access を外して 200 を返す構成に変えても 200 は正常なので影響しない。
* **リダイレクトは追従しない**設計。追従すると Access のログイン画面 200 を
  取りに行き、オリジン停止を「正常」と誤認する（`tests/test_monitor_health.py`
  の `test_probe_does_not_follow_redirect` で固定）。
* ローカル health の取得は `HTTP(S)_PROXY` を迂回する（ループバック宛を
  プロキシに送ると接続拒否が 502 に化け、DB障害と誤分類されるため）。

### 3.3 通知先の設定（秘密情報）

通知先 URL は **repo にも systemd unit にも書かない**。次のファイルに置く。

```bash
mkdir -p ~/.config/global-civil-api-catalog
cp deploy/monitor.conf.example ~/.config/global-civil-api-catalog/monitor.conf
chmod 600 ~/.config/global-civil-api-catalog/monitor.conf
# エディタで CATALOG_ALERT_WEBHOOK_URL=... を設定（Slack Incoming Webhook 等）
```

* unit 側は `EnvironmentFile=-%h/.config/global-civil-api-catalog/monitor.conf`
  を参照する。**`-` 付き**なので、ファイルが無くても監視は動作する（通知だけ
  がスキップされる）。
* 通知本文は Slack / Teams 互換の `{"text": "..."}`（1 メッセージ）。
  検知時刻・各チェックの判定・確認コマンド・Runbook の場所を含む。
* URL は**環境変数からのみ**読む（CLI 引数で受けると `ps` と journal に残る）。
* 既にホスト内に共有の Slack Webhook がある場合、その URL を
  `CATALOG_ALERT_WEBHOOK_URL` に転記してよい（他プロジェクトの設定ファイルは
  読まない・参照しない）。
* 設定の実体は `deploy/monitor.conf.example`（空値のテンプレートのみコミット）。

### 3.4 通知が失敗したとき

* 送信失敗（Webhook 停止・HTTP 5xx・タイムアウト）でも**監視は落ちない**。
  exit code は健康状態だけで決まり、失敗内容は journal に
  `ALERT: 通知失敗（監視結果は変えない）: ...` として残る。
* 経路2（`alert@.service`）では、**通知先が未設定なら静かに exit 0**
  （unit を failed にしない）。実際に POST を試みて失敗した場合のみ exit 1。
* 通知が届かない疑いがあるときは、まず手動で dry-run せずに実行し、次に
  `--dry-run` で判定だけを確認する:

```bash
python3 scripts/monitor_health.py --json          # 送信あり（異常時）
python3 scripts/monitor_health.py --json --dry-run  # 送信なしで判定のみ
```

### 3.5 誤検知（false positive）時の対処

| 症状 | 見分け方 | 対処 |
|---|---|---|
| 公開URL `DEGRADED`（404 など） | `curl -s -o /dev/null -w '%{http_code}' https://api.mirai-dx-platform.com/` が 404/429 | Cloudflare の Tunnel route / Access 設定を確認。メンテ中の一時的なものなら timer を一時停止（下記） |
| ローカル `FAIL`（応答なし）なのにプロセスが動いている | `systemctl --user status ...api.service`、`curl 127.0.0.1:49232/api/v1/health` | 一時的な listen 遅延なら次回 5 分で復帰。継続するなら API の journal を確認 |
| ローカル `DEGRADED` だが実際は正常 | `python scripts/health_check.py` で再確認 | 監視先の取り違え（`--local-url` が web の `/api/health` を指していないか）を確認 |
| Cloudflare 側の一時 5xx | Cloudflare Status / ダッシュボード Analytics | 外部要因。復旧を待ち、必要なら timer を一時停止して通知を止める |
| 同じ障害の通知が繰り返し届く | 状態ファイルの `last_run_at` / `last_status` を確認 | 通常は遷移時のみ。届き続けるなら状態ファイルが書けていない（journal の `状態ファイル書き込み失敗`） |
| watchdog から「heartbeat 失効」が届く | `systemctl --user status ...monitor.timer`、`last_run_at` | §3.7 の Runbook の順で復旧する |

計画メンテ・誤検知時の一時停止と再開（**本番サービスは止めない**）:

```bash
systemctl --user stop global-civil-api-catalog-monitor.timer   # 通知を止める
systemctl --user start global-civil-api-catalog-monitor.timer  # 再開（次回 5 分区切り）
systemctl --user list-timers global-civil-api-catalog-monitor.timer
```

### 3.6 遷移通知の仕様（task-6）

`scripts/monitor_health.py` は実行のたびに状態ファイル
`~/.local/state/global-civil-api-catalog/monitor-state.json` を更新し、
**判定が変わった時だけ** Webhook へ送る（5分ごとの重複通知を止める）。

| フィールド | 意味 |
|---|---|
| `last_run_at` | monitor が実行された時刻（watchdog の死活判定に使用） |
| `last_ok_at` | 最後に全チェック OK だった時刻（未復旧なら null） |
| `last_status` | 最後の判定（OK / DEGRADED / FAIL） |
| `previous_status` | その前の判定 |
| `consecutive` | 同一状態が連続した回数 |
| `incident_started_at` | 現在のインシデント開始時刻（復旧で null） |
| `last_recovery_at` / `last_recovery_duration_sec` | 直近の復旧時刻と異常継続時間 |

| 遷移 | kind | 通知 | 備考 |
|---|---|---|---|
| 初回 = 異常 | `INITIAL` | する | 状態ファイル消失時も同様（1回だけ） |
| 初回 = OK | `INITIAL` | しない | 正常観測を通知しない |
| OK → DEGRADED/FAIL | `INCIDENT` | する | インシデント開始。`incident_started_at` を記録 |
| DEGRADED ↔ FAIL | `CHANGE` | する | 重大度変化。インシデント開始時刻は保つ |
| 異常 → OK | `RECOVERY` | する | ✅ 復旧通知。異常継続時間を本文に含む |
| 同一状態の連続 | `null` | しない | `no-change`。`--json` の `transition` は null |

* 通知本文には `遷移: OK → FAIL（INCIDENT）` のように from/to/kind を含める。
* 状態ファイルは atomic に書く（tmp + `os.replace`、mode 0600）。書けなくても
  監視結果は変えず、journal に `状態ファイル書き込み失敗` を残す。
* `--dry-run` は通知も状態更新もしない（判定だけ）。

### 3.7 監視の死活監視（dead man's switch）

5分間隔の monitor が**動かなくなった**ことを検知するのが watchdog。
`scripts/check_monitor_heartbeat.py` が 15 分間隔で `last_run_at` を見る。

```bash
systemctl --user status global-civil-api-catalog-watchdog.timer
python3 scripts/check_monitor_heartbeat.py --json           # 手動確認（通知あり）
python3 scripts/check_monitor_heartbeat.py --json --dry-run # 通知なしで判定のみ
cat ~/.local/state/global-civil-api-catalog/monitor-state.json
```

| 状態 | exit | 動作 |
|---|---|---|
| `last_run_at` が 900 秒以内 | 0 | 何もしない |
| 900 秒超（失効） + Webhook 設定あり | 1 | 「監視 heartbeat 失効」を Webhook へ POST |
| 900 秒超 + Webhook 未設定 | 0 | journal に警告のみ（通知チャネルが無いだけ） |
| `--dry-run` で失効 | 1 | 送信せず判定のみ |

**なぜ `last_ok_at` ではなく `last_run_at` か**: 障害が継続している間
`last_ok_at` は古いままなので、それを死活判定に使うと「監視が死んだ」と
誤認して 15 分ごとに重複通知する。実行の有無（死活）とサービス健全性
（`last_status` / `last_ok_at`）は分けて扱う。

#### Runbook: watchdog 通知を受けたら

1. 通知本文の `last_run_at` / `last_status` / `last_ok_at` を確認する。
2. monitor timer の状態を見る:

   ```bash
   systemctl --user status global-civil-api-catalog-monitor.timer
   systemctl --user list-timers --all | grep monitor
   journalctl --user -u global-civil-api-catalog-monitor -n 50 --no-pager
   ```

3. timer が止まっていれば再開する（本番サービスは止めない）:

   ```bash
   systemctl --user start global-civil-api-catalog-monitor.timer
   systemctl --user start global-civil-api-catalog-monitor.service   # 即時1回
   ```

4. 状態ファイルの権限・破損を確認し、必要なら作り直す:

   ```bash
   ls -l ~/.local/state/global-civil-api-catalog/
   rm -f ~/.local/state/global-civil-api-catalog/monitor-state.json   # 次回実行で再生成
   ```

5. 手動実行で heartbeat を更新し、watchdog が OK になることを確認:

   ```bash
   python3 scripts/monitor_health.py --json
   python3 scripts/check_monitor_heartbeat.py --json   # WATCHDOG: OK
   ```

6. 監視が復旧しても**サービス自体が異常**なら、通常の §4 インシデント手順へ。

### 3.8 未実装・残課題

1. `scripts/validate_catalog.py` の WARNING と Webhook 配信失敗の自動通知
2. 週次検証失敗（`scheduled-verify`）からの GitHub Issue 自動起票
3. 通知先の二重化（Slack + メール等）
4. watchdog 通知の抑制（現状は失効中 15 分ごとに通知する。monitor 復旧まで
   繰り返すのは意図的だが、長時間障害では Slack 側の抑制を併用する）

## 4. 障害対応フロー（インシデント手順）

1. **検知**: 監視 Webhook / `journalctl` / CI で異常を確認
   - 通知本文の `local_api` / `public_edge` の判定と `http_status` を見る
   - `python3 scripts/monitor_health.py --json` で現在の状態を再取得
2. **切り分け**: Web / API / DB / Tunnel のどこで起きているか
   - `systemctl --user status` 4 サービス
   - `curl` ヘルス 2 本（`/api/health`、`/api/v1/health`）
   - `journalctl --user -u ... -n 100` で直近エラー
   - `systemctl --user list-timers` で監視・バックアップ timer が動いているか
3. **復旧**:
   - プロセス再起動: `systemctl --user restart global-civil-api-catalog-api.service`
     （Web も落ちていれば `global-civil-api-catalog-web.service` も）
   - DB 異常: `systemctl --user status postgresql` → 必要なら PITR（docs/backup-restore.md）
   - コード起因: 原因修正 → テスト → 承認済み CI 経路で再デプロイ
   - バックアップ失敗: `journalctl --user -u global-civil-api-catalog-db-backup -n 100`
     で原因（ディスク不足・権限・pg_dump のメジャー不一致）を確認し、
     手動実行 `python3 scripts/db_backup.py --keep 14` で再現・復旧
4. **記録**: 原因・影響・復旧手順・再発防止を Issue または reports/handoff に記録
5. **自動 rollback 条件**: 主要 API 停止・認証不能・DB 異常・critical 脆弱性 → 事前検証済み rollback（docs/operations.md）

## 5. 停止条件

- 対象環境・リソースが一意に特定できない
- バックアップ・復旧手段なしに破壊的操作が必要
- critical セキュリティ問題が解消できない

いずれも無理な続行をせず、停止理由・影響・代替案・再開条件を報告する。
