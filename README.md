# Global Civil API Catalog

🏗️ **土木建設で使える国内外API・公開データを、現場判断・技術検討・研究・社内IT運用で迷わず使うための共通台帳です。**

🖥️ 本番プラットフォーム: **Linux（systemd ユーザーサービス）＋ Cloudflare Tunnel**  
🔌 ポート: 既定 **49231**（競合時は空きポートへ自動移行し `deploy/PORT.lock` に記録）  
🌐 アクセスURL: `https://api.mirai-dx-platform.com`（Cloudflare Access 認証経由）／ LAN: `http://192.168.0.185:49231`

## このシステムで分かること

```mermaid
flowchart LR
  A["🌐 公開データ・API"] --> B["📚 API台帳"]
  B --> C["✅ 接続検証"]
  C --> D["⭐ 優先度評価"]
  D --> E["🗺️ 現場・設計・研究・IT運用で利用"]
```

| アイコン | 内容                                     |
| -------- | ---------------------------------------- |
| 📚       | API名、提供元、公式URL、データ形式を確認 |
| 🔑       | APIキー要否、認証方式、利用条件を確認    |
| ✅       | 接続検証結果、注意点、サンプルを確認     |
| ⭐       | 信頼度、接続優先度、本格利用候補を確認   |
| 📝       | 登録APIごとの利用説明と注意点を確認      |
| 📤       | Markdown、CSV、JSONで成果物を出力        |

## 読者別ガイド

### 🧭 非エンジニア・企画管理担当向け

この台帳は「どの公開データが使えそうか」を一覧で見るための入口です。APIやプログラムの知識がなくても、Web UIで提供元、用途、利用条件、信頼度を確認できます。

見る場所:

- `API Catalog`: 登録済みデータ50件の一覧
- `Latest Verification`: 接続確認の結果
- `Exports`: 会議資料や検討資料に使える出力ファイル

判断の流れ:

```mermaid
flowchart TD
  A["📌 使いたい用途を決める"] --> B["🔍 カテゴリ・キーワードで探す"]
  B --> C["⭐ 信頼度と優先度を見る"]
  C --> D["⚠️ 利用条件とリスクを見る"]
  D --> E["✅ 採用候補にするか判断"]
```

### 👷 土木建設現場管理・監督者向け

現場では、天気、河川、防災、地図、地形などを素早く確認する用途を想定しています。現場判断に直結するデータは、`本格利用候補` または `実装接続済` を優先してください。

主な確認ポイント:

- 🌦️ 気象: 気象庁 天気予報JSON
- 🌊 河川・水文: 水位、流量、雨量、USGS Water
- 🛡️ 防災: 洪水、土砂災害、津波、高潮
- 🗺️ 地図: 地理院標準地図、淡色地図、写真タイル

```mermaid
flowchart LR
  A["現場状況"] --> B{"必要な情報"}
  B --> C["🌦️ 気象"]
  B --> D["🌊 河川"]
  B --> E["🛡️ 防災"]
  B --> F["🗺️ 地図"]
  C --> G["施工判断"]
  D --> G
  E --> G
  F --> G
```

### 📐 土木建設技術者向け

設計、施工計画、候補地評価、リスク判定で使えるデータソースを整理しています。`connection_priority` が高いものから検証すると、後続システムへ組み込みやすくなります。

優先データ例:

- 地理院標準地図タイル: 共通ベースマップ
- 地理院標高タイル: 標高、勾配、地形確認
- 国土数値情報 行政区域: 位置判定、区域判定
- 国土数値情報 洪水浸水想定区域: 候補地リスク
- PLATEAU 3D都市モデル: BIM/CIM、3D都市検討

確認順:

```mermaid
flowchart TD
  A["🗂️ データ候補"] --> B["形式: JSON / GeoJSON / Tile / CityGML"]
  B --> C["利用条件・出典表記"]
  C --> D["接続容易性"]
  D --> E["業務適合度"]
  E --> F["後続システム採用"]
```

### 🔬 土木建設研究者向け

国内外のデータ比較、研究テーマ探索、論文・実証実験のデータ選定に使えます。国内データだけでなく、NOAA、USGS、OpenStreetMap、OpenAQ、NASA系データも登録対象にしています。

研究用途の見方:

- 🌏 `region`: JP、US、Globalで比較
- 🧪 `data_formats`: 解析可能な形式か確認
- 📅 `update_frequency`: 時系列研究に使えるか確認
- ⚖️ `license_note`: 論文、発表、二次利用時の条件を確認

```mermaid
flowchart LR
  A["研究テーマ"] --> B["国内データ"]
  A --> C["海外データ"]
  B --> D["比較・検証"]
  C --> D
  D --> E["再現可能なデータ選定"]
```

### 🖥️ 社内IT部門・システム運用管理者向け

このリポジトリは、後続システムが外部APIを安全に使うための基礎台帳です。APIキー、秘密情報、本番データは保存しません。本番は **Linux ネイティブ Python + systemd ユーザーサービス + Cloudflare Tunnel** で稼働します（2026-07-30 に Windows から移行。Docker は開発・検証用の代替手段）。

**Linux（本番 origin）**

- 公開URL: `https://api.mirai-dx-platform.com`（Cloudflare Tunnel + Access 経由）/ LAN: `http://192.168.0.185:49231`
- 起動方式: systemd ユーザーサービス3本（ネイティブ Python / Docker 不使用）
  - `global-civil-api-catalog-web.service` — Web UI（`:49231`）
  - `global-civil-api-catalog-api.service` — 編集用 API v1（`127.0.0.1:49232`、環境変数は `deploy/api.env.example` 参照）
  - `gc-api-catalog-cloudflared.service` — Cloudflare Tunnel コネクタ
- ヘルスチェック: `curl http://127.0.0.1:49231/api/health`

**Windows 11（旧本番 / 2026-07-30 撤去済み）**

旧 Windows 本番環境（Task Scheduler + ネイティブ Python + cloudflared）は 2026-07-30 に撤去し、本番は Linux へ一本化しました。Windows 用スクリプト（`deploy/register-windows-service.ps1` ほか）と Docker 構成は、開発・検証用の代替手段として残置しています（詳細と撤去記録: [運用メモ](docs/operations.md)）。

編集・承認UI（ログイン/CRUD/承認）を使う場合は、Web UI に加えて api_v1 バックエンドの常駐が必要です（[運用メモ](docs/operations.md) 参照）。

```mermaid
flowchart TD
  T["☁️ Cloudflare Access + Tunnel<br/>api.mirai-dx-platform.com"] --> C
  A["🐧 Linux: systemd user units (ネイティブ Python)"] --> C["web/server.py :49231"]
  C --> D["Web UI / JSON API"]
  C -->|"/api/v1・/auth をプロキシ"| E["web/api_v1.py (FastAPI) 127.0.0.1:49232"]
  E --> N[("Neon PostgreSQL")]
  D --> F["利用者"]
  D --> G["後続システム"]
```

> 🚨 **注意（2026-09-13 実測）**: 上の図の `Neon PostgreSQL` は**現在稼働していません**。
> 本番 `api.env` の接続先が Neon（`password authentication failed`）を指したままであり、
> **api_v1 の書込層・RBAC・監査は停止**しています。ローカル PostgreSQL
> （`127.0.0.1:5432` / `global_civil_api_catalog`）はデータを保持して稼働しているため、
> **接続先の是正が必要**です。詳細と手順: [運用メモ](docs/operations.md) /
> [バックアップ・復旧手順](docs/backup-restore.md) §5。
> なお DB 障害を検知できるよう `/api/v1/health` は **503 + `status=degraded`** を
> 返すよう修正済みです。

## 🖥️ Web UI の主な画面

| 画面                    | 内容                                                                                                                                                                                                                                          |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 📊 採用ダッシュボード   | スコア・接続ステータス・優先度の全体像。カテゴリ分布・最新検証結果を一望                                                                                                                                                                      |
| 🎯 採用適合度マップ     | 横軸=事業適合度（business_fit）／縦軸=連携実装容易性（integration）／点サイズ=接続優先度 の散布図                                                                                                                                             |
| 📚 API台帳              | 検索・絞り込み・スコア比較と各APIの詳細・接続情報                                                                                                                                                                                             |
| 🗺️ 地理空間ライブマップ | OpenStreetMap のタイルを実接続して表示。ベースマップは OSM 標準（OSM-TILE-001）／Humanitarian HOT（OSM-HOT）／CyclOSM（OSM-CYCLOSM）／地理院 淡色・標準 から選択。ハザード等のカタログタイルは重ね合わせレイヤとして透過度調整つきでオン/オフ |
| 📤 成果物エクスポート   | Markdown / CSV / JSON の生成・ダウンロード                                                                                                                                                                                                    |
| ⚖ 採用候補比較          | API台帳で複数候補を選択し、スコア・利用条件・接続情報を横並びで比較                                                                                                                                                                           |
| 📥 OpenAPI インポート   | OpenAPI 3.x のJSONからエントリ候補を自動生成し、重複検出つきで下書き（レビューキュー）へ投入                                                                                                                                                  |
| 🔔 マイタスク           | ロール別のレビュー・承認・差し戻し対応タスクを一覧表示し、その場でワークフロー操作可能                                                                                                                                                        |
| 🕸 Webhook 通知          | エントリ作成・更新・削除・復元・ワークフロー遷移を外部URLへHMAC署名付きで通知（管理者が登録・テスト・停止可能）                                                                                                                               |
| 🧾 監査CSV出力          | 監査ログをCSVで一括出力（レビュー証跡・監査資料用）                                                                                                                                                                                           |
| 🖨 印刷用帳票            | 全APIの帳票HTMLを生成し、ブラウザの「印刷→PDFに保存」で帳票化                                                                                                                                                                                 |

```mermaid
flowchart LR
  A["📊 採用ダッシュボード"] --> B["🎯 適合度マップで候補比較"]
  B --> C["📚 API台帳で詳細確認"]
  C --> D["🗺️ ライブマップで実接続確認"]
  D --> E["📤 成果物として出力"]
```

## 現在の登録状況

| 項目                | 件数 |
| ------------------- | ---: |
| API・公開データ台帳 | 50件 |
| 接続検証結果        | 30件 |
| 実装接続候補        |  5件 |
| 本格利用候補        |  3件 |

- データ状態: **production**
- 取込元: `web/Global Civil API Catalog.html` のClaude Design本番台帳リソース
- 確認API: `/api/metadata`（稼働ホスト上）

本格利用候補:

- 🗺️ 地理院標準地図タイル
- 🧭 国土数値情報 行政区域
- 🌦️ 気象庁 天気予報JSON

## 成果物

| 成果物                         | 内容                             |
| ------------------------------ | -------------------------------- |
| `export/API台帳.md`            | 登録データ一覧                   |
| `export/接続優先度.md`         | 優先順位とリスク                 |
| `export/接続検証結果.md`       | 接続確認の履歴                   |
| `export/本格利用候補.md`       | 後続システムで使う候補           |
| `export/API台帳_帳票.html`     | 印刷・PDF化用の全API帳票         |
| `export/api_catalog.csv`       | 表計算・BI向け一覧               |
| `export/catalog_metadata.json` | 本番台帳の取込元、件数、ハッシュ |

Web UIの `Exports` では、各成果物を画面で開くか、ファイルとしてダウンロードできます。

### 🔄 台帳ステータスの是正（検証結果 → 台帳）

最新の検証結果にもとづいて `last_checked_at` を更新し、`success` 済みの
`調査中` / `接続候補` を `接続検証済` へ昇格します（自動降格はしません）。

```bash
python scripts/reconcile_catalog_status.py            # dry-run（既定・書込なし）
python scripts/reconcile_catalog_status.py --write    # 台帳を更新
python scripts/score_catalog.py --write               # スコア再計算（昇格後は必須）
python scripts/export_markdown.py                     # 帳票再生成
python scripts/validate_catalog.py                    # 0 warning を確認
```

ルールと実績は [APIライフサイクル](docs/api-lifecycle.md) §6 を参照。

## ⚠️ 既知の制約

| 区分                  | 内容                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 📚 台帳カバレッジ     | 登録50件・検証結果30件。接続検証済ステータスは23件、本格利用候補は3件、未検証20件は今後の検証待ち（2026-12-08 に検証結果から自動是正。詳細は `docs/api-lifecycle.md` §6）                                                                                                                                                                                                                                                                                                                                                            |
| 🔑 認証・アクセス制御 | 静的 Web UI（`web/server.py`）自体はログイン機構を持たず、社内 LAN + 外部公開時は Cloudflare Access（One-Time PIN）で保護する。API v1 レイヤ（`web/api_v1.py`）はログイン認証 + 5 ロール RBAC を実装済みで、書込系（登録・更新・論理削除）は認証必須。認証方式は既定で**ローカルユーザー/パスワード**（`scripts/create_local_user.py` で管理・5回失敗で15分ロック）、`CATALOG_AUTH_MODE=oidc` 設定時のみ Entra ID OIDC（詳細: `docs/entra-id-setup.md`）。ロールごとに許可される API 操作の一覧は `docs/rbac-role-matrix.md` を参照 |
| 🧪 テスト網羅性       | 約200件のテストを実装（DB 依存テストは CI の PostgreSQL でも実行、Playwright E2E は専用 CI ジョブで実行）。コネクタ単位のカバレッジは限定的                                                                                                                                                                                                                                                                                                                                                                                         |
| 🔍 静的解析           | CI に lint (ruff)・型チェック (mypy)・依存関係セキュリティスキャン (pip-audit) を追加済み                                                                                                                                                                                                                                                                                                                                                                                                                                           |

## 🧪 MVP / デモ環境（Prototype）

関係者レビュー用に、**架空ダミーデータのみ**で動く MVP 環境を用意しています。
本番データ・本番DB・実在企業/個人情報は一切使っていません（全値が `デモ用（架空）` と明示）。

| 項目           | 内容                                                                                                                                                                                               |
| -------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| デモデータ     | `data/demo/api_catalog.json`（8件・全ステータス網羅）、`verification_results.json`（成功/警告/失敗/スキップの10件）、`workflow_states.json`（draft/in_review/pending_approval/rejected/published） |
| デモユーザー   | `demo-admin` / `demo-editor` / `demo-verifier` / `demo-approver` / `demo-viewer`（パスワードはすべて `DemoPassw0rd!2026`。デモ専用・本番禁止）                                                     |
| Webhook        | `http://127.0.0.1:49339/webhook-echo` へイベント配信（配信履歴は `data/demo/webhook_deliveries.jsonl`）                                                                                            |
| 主なデモフロー | ログイン → マイタスク確認 → 新規登録（draft）→ レビュー依頼 → レビューOK → 承認・公開 → 監査CSV出力 → Webhook配信確認                                                                              |
| 追加デモ機能   | 採用候補比較、OpenAPI インポート（下書き生成＋重複検出）、印刷用帳票（PDF化）、監査CSV、キーワード検索強化                                                                                         |

### 起動（ローカル）

```bash
bash scripts/run_demo_stack.sh start   # Postgres + api_v1 + WebUI + webhook echo
# WebUI:  http://127.0.0.1:49331  （demo-admin / DemoPassw0rd!2026）
# API:    http://127.0.0.1:49332/api/v1/health
bash scripts/run_demo_stack.sh stop    # 停止（デモ用コンテナ/プロセスのみ）
```

### 公開URL（MVP用サブドメイン＋規定ドメイン）

- 本番: `https://api.mirai-dx-platform.com`（既存）
- MVP/Prototype: `https://gc-api-catalog-mvp.mirai-dx-platform.com`（Cloudflare Tunnel＋Access。本番と同じ許可ポリシーで保護）

## 📌 関連ドキュメント

| リンク                                                       | 読む人         | 内容                           |
| ------------------------------------------------------------ | -------------- | ------------------------------ |
| [技術スタック](docs/technical-stack.md)                      | IT部門・開発者 | 構成、コマンド、Docker、CI     |
| [運用メモ](docs/operations.md)                               | IT運用管理者   | systemd、Docker、固定ポート    |
| [接続検証計画](docs/verification-plan.md)                    | 技術者・IT部門 | 検証対象、判定、保存ルール     |
| [APIライフサイクル](docs/api-lifecycle.md)                   | 技術者・IT部門 | 状態遷移、台帳ステータス是正   |
| [SLO](docs/slo.md)                                           | IT部門・運用   | 可用性・性能・RPO/RTO の目標   |
| [利用方針](docs/usage-policy.md)                             | 全利用者       | データ登録、秘密情報、利用条件 |
| [要件定義書](Global-Civil-API-Catalog_要件定義書.md)         | 企画・管理者   | 目的、スコープ、受入条件       |
| [詳細仕様設計書](Global-Civil-API-Catalog_詳細仕様設計書.md) | 技術者・開発者 | データ設計、API設計、将来構成  |
