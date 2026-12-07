# 🧪 容量・バースト耐性の実測（2026-12-08 / Batch 3）

> 契機: 負荷試験ハーネスで demo Web UI に 10 同時接続をかけたところ、**66.68% が接続エラー**
> （0ms・応答なし）になった。原因は `socketserver` の accept queue 既定値 **5**。
> `web/server.py` に `CatalogHTTPServer.request_queue_size = 128` を実装し、
> 同一条件で再測して改善を確認した。

## 1. 変更

| 対象 | 変更 |
| --- | --- |
| `web/server.py` | `CatalogHTTPServer(ThreadingHTTPServer)` を追加し `request_queue_size = 128`。`daemon_threads` は標準のまま |
| `tests/test_web_server.py` | accept queue が 128 以上であることを不変条件として固定 |

### 根本原因

`socketserver.TCPServer.request_queue_size` の既定は **5**。バースト時にカーネルの
accept キューがあふれると、アプリが accept する前に接続がリセットされる。
5 同時では全件成功し、10 同時では 66.68% が失敗したことから、キュー長が律速と特定した。

## 2. 実測（同一ホスト・ループバック）

| 条件 | 同時数 | 総リクエスト | エラー率 | p95 |
| --- | ---: | ---: | ---: | ---: |
| 修正前（demo 49331・10同時30秒） | 10 | 11,421 | **66.68%** | 4.9 ms ※エラーは0ms |
| 修正後（新版サーバ 49341・10同時15秒） | 10 | 12,786 | **0.00%** | 18.8 ms |

- 修正後は `/api/catalog` 4,262件・`/api/metadata` 4,260件を含め全件 200。
- p95 18.8ms は SLO（≤300ms）に対して十分。

## 3. 本番スモーク（参考・Batch 2 実測）

`scripts/load_test.py --base-url http://127.0.0.1:49231 --concurrency 5 --duration 10 --allow-production`

| パス | 総数 | エラー率 | p95 |
| --- | ---: | ---: | ---: |
| `/api/health` | 2,801 | 0.00% | 8.59 ms |
| `/api/catalog` | 2,801 | 0.00% | 10.97 ms |
| `/api/metadata` | 2,801 | 0.00% | 9.39 ms |
| **合計** | **8,403** | **0.00%** | **10.04 ms** |

## 4. 制約と次の測定

- `scripts/load_test.py` は安全弁として **本番 5同時/10秒**・**非本番 10同時** を上限にしている。
  25/50 同時の段階試験には上限緩和（明示フラグ）が必要で、本バッチでは実施していない。
- 本番は Cloudflare Tunnel / Access を経由するため、今回の数値は**アプリ層の上限**であり
  エンドツーエンドの容量ではない。四半期レビューで段階試験を計画する（`docs/operations-review.md`）。
- 修正は次回デプロイ（`scripts/deploy_release.sh`）で本番に反映される。
