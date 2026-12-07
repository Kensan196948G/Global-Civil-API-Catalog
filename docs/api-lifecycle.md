# 📜 API定義ライフサイクル管理（epic #48）

## 1. 🎯 目的

各カタログエントリに owner(データ所有者) / steward(データスチュワード) / reviewer(レビュー担当) /
support contact(問い合わせ先) を記録し、**API定義自体の存続状態**(ライフサイクル)を管理する。

これは要件定義書 11 章および Issue #44 で指摘された「提供終了/利用終了」専用ステータス欠落問題
（`connection_status='除外'` と意味が異なるにもかかわらず区別する手段がなかった問題）を解消する。

## 2. 🧭 責務分担 — `lifecycle_status` と `entry_workflow.state`(#47) の違い

同じカタログエントリに2種類の「状態」が存在するため、混同しないよう明確に分離する。

| フィールド                         | 管轄 Epic | 対象                                                       | 例                                                                    |
| ---------------------------------- | --------- | ---------------------------------------------------------- | --------------------------------------------------------------------- |
| `catalog_entries.lifecycle_status` | #48(本書) | **API定義そのもの**が現在有効か・提供中か・廃止済みか      | `draft` / `active` / `deprecated` / `retired`                         |
| `entry_workflow.state`             | #47       | **レコード値の変更**が編集→レビュー→承認のどの段階にあるか | `draft` / `in_review` / `pending_approval` / `published` / `rejected` |

- 両者は独立した状態機械であり、片方の遷移がもう片方を自動的に変更することはない。
- 遷移操作はいずれも `entry_workflow`／`lifecycle_status` の値のフィールド更新として扱われ、
  #47 の監査ログ・版管理の仕組み（`record_audit` / `snapshot_entry`）を共通で利用する
  （設計書 §5.2 の方針どおり）。
- 語彙が偶然 `draft` を共有しているが意味は異なる点に注意（前者は「API定義がまだ下書き段階」、
  後者は「値の変更が未提出」）。

## 3. 🔄 `lifecycle_status` の状態遷移ルール

```
draft ──────────────▶ active
                        │
                        ├──▶ deprecated ──▶ retired
                        │
                        └──────────────────▶ retired
```

| 遷移元       | 遷移先       | 意味                                            |
| ------------ | ------------ | ----------------------------------------------- |
| `draft`      | `active`     | API定義の初回公開・提供開始                     |
| `active`     | `deprecated` | 非推奨化（新規利用は非推奨、既存利用は継続可）  |
| `active`     | `retired`    | 即時の提供終了/利用終了（後継なし、緊急停止等） |
| `deprecated` | `retired`    | 猶予期間終了後の正式な提供終了/利用終了         |

`retired` は終端状態であり、そこからの遷移は許可しない（要件定義書 11 章「利用終了」に対応する恒久ステータス）。
新規作成されたエントリは `lifecycle_status` カラムの `server_default` により `active` から開始する
（既存データの後方互換のための挙動と同一。将来的に「まだ定義中」の状態から始めたい場合は
`draft` を明示的に指定する API 拡張を別Issueで検討する）。

不正な遷移は `POST /api/v1/entries/{entry_id}/lifecycle` が `400 Bad Request` を返し拒否する。

## 4. 🔌 API

### `POST /api/v1/entries/{entry_id}/lifecycle`

- 権限: `Catalog.Editor` または `Catalog.Admin`（`require_editor` 相当）
- リクエスト: `{"lifecycle_status": "deprecated", "reason": "後継APIへ移行のため"}`
- 成功時: `entry_workflow` とは独立に `catalog_entries.lifecycle_status` /
  `lifecycle_updated_at` を更新し、`record_audit`(action=`lifecycle_transition`) と
  `dispatch_webhooks`(event=`entry.lifecycle_transition`) を実行する。
- 不正な遷移: `400`。エントリ不在/論理削除済み: `404`。

### `POST /api/v1/entries`, `PATCH /api/v1/entries/{entry_id}`

- `owner` / `steward` / `reviewer` / `support_contact` を任意項目として受け付ける
  （自由記入のテキスト。氏名・部署・連絡先メール等、業務上の連絡先情報を想定）。
- `lifecycle_status` はこれらのエンドポイントからは変更できない
  （専用の `/lifecycle` エンドポイントのみが遷移ルールを強制できる）。

### `GET /api/v1/entries`, `GET /api/v1/entries/{entry_id}`

- レスポンスに `owner` / `steward` / `reviewer` / `support_contact` /
  `lifecycle_status` / `lifecycle_updated_at` を含む。

### `GET /api/v1/entries/stewardship-gaps`

責任者未設定・ライフサイクル停滞エントリの検出用（Completion Criteria 対応）。

```json
{
  "missing_owner_steward": [ {"id": "...", "name": "...", "owner": null, "steward": null, ...} ],
  "stale_deprecated": [ {"id": "...", "lifecycle_status": "deprecated", "lifecycle_updated_at": "...", ...} ],
  "stale_deprecated_threshold_days": 90
}
```

- `missing_owner_steward`: `owner` と `steward` の両方が未設定のエントリ。
- `stale_deprecated`: `lifecycle_status='deprecated'` のまま `lifecycle_updated_at` から
  90日以上経過しているエントリ（`STALE_DEPRECATED_DAYS` で定義。設計書 §5.2 の
  「週次検証バッチへの検査追加」は本エントリポイントを叩く形で epic #49 側の通知機構と
  連携させる想定。バッチ本体への組み込みは本PRの対象外・残課題とする）。
- 認証: 読み取り専用 API と同じ可視性ルール（匿名は `published` のみ、staff は全件）。

## 5. 🗄️ スキーマ

`migrations/versions/20260906_07_owner_lifecycle.py`（additive、既存データは全て `active` として
バックフィル）。

```sql
ALTER TABLE catalog_entries
  ADD COLUMN owner               text,
  ADD COLUMN steward             text,
  ADD COLUMN reviewer            text,
  ADD COLUMN support_contact     text,
  ADD COLUMN lifecycle_status    text NOT NULL DEFAULT 'active'
      CHECK (lifecycle_status IN ('draft','active','deprecated','retired')),
  ADD COLUMN lifecycle_updated_at timestamptz;
```

### 設計書 §5.1 との差異（技術判断の記録）

`docs/epic-detailed-design-q4.md` §5.1 の初期スケッチでは連絡先を
`jsonb`（`{name, org, email}`）で持つ案を示していたが、実装時の Issue #48 詳細指示に基づき、
シンプルな `text` カラム（自由記入）を採用した。理由:

- CRUD スキーマ（`web/api_v1.py` の `EntryCreate`/`EntryPatch`）がフラットな文字列のままで済み、
  ネストしたバリデーションモデルが不要。
- 現段階では連絡先の構造化検索（組織名での絞り込み等）の要件がなく、過剰設計を避けた。
- 将来的に構造化が必要になった場合も、`text` → `jsonb` への移行は additive な
  expand-and-contract で対応可能（後方互換を維持したまま拡張できる）。

`lifecycle_changed_at` という初期案のカラム名は `lifecycle_updated_at` に統一した
（`entry_workflow.updated_at` や `catalog_entries.updated_at` との命名一貫性のため）。

## 6. 🔄 検証結果にもとづくステータス是正（データ品質 H-9 / H-10）

`data/api_catalog.json` の `last_checked_at` と `connection_status` は、検証バッチの
実行だけでは更新されず、実態とずれることがあった。2026-12-08 の品質調査で次の2件を
確認したため、`scripts/reconcile_catalog_status.py` で説明可能な形で是正する。

- **H-9（鮮度の固定）**: `last_checked_at` が全50件 `2026-06-18` のまま固定され、
  実際の最終確認日を反映していなかった。
- **H-10（昇格漏れ）**: 最新の実接続検証が `success` なのに `connection_status` が
  `調査中` / `接続候補` のまま残っていた（17件）。

### 6.1 是正ルール

| # | 対象           | 条件                                                              | 動作                                             |
| - | -------------- | ----------------------------------------------------------------- | ------------------------------------------------ |
| 1 | `last_checked_at` | 最新の verification result が存在する                          | `verified_at` を **UTC 日付** に直して更新       |
| 2 | `last_checked_at` | 最新の verification result が存在しない                        | **変更しない**（検証していない日付を書かない）   |
| 3 | `connection_status` | 最新 result が `success` かつ status が `調査中` / `接続候補` | `接続検証済` へ昇格                              |
| 4 | `connection_status` | 最新 result が `success` 以外                                  | **自動降格しない**（下記 6.2）                   |

- 「最新」は `verification_results.json` の `verified_at` が最大のレコード。
  同時刻の重複は入力順で後勝ち（`catalog_utils.latest_verification_by_api` と同一）。
- `verified_at` にタイムゾーンが無い場合は UTC とみなす。既存データはすべて `+00:00` 付き。
- 対象は台帳 JSON（`data/api_catalog.json`）であり、DB（`catalog_entries`）は
  本スクリプトの対象外。本番DBへの反映は別途デプロイ手順で行う。

### 6.2 自動降格しない方針

最新の検証が `failure` / `warning` でも、**ステータスを自動で下げない**。

- 「接続できなかった」と「利用をやめる」は別の判断であり、失敗＝降格と機械的に
  決めると、一時的な障害やレート制限で運用中のAPIを候補へ落としてしまう。
- 降格はビジネス判断（代替APIの有無、再検証結果、利用中プロジェクトへの影響）を
  伴うため、人間のレビューを必須とする。
- 代わりに、到達済みステータス（`接続検証済` / `実装接続済` / `本格利用候補`）に
  非successの最新結果が付いているレコードを **warning として列挙** し、
  レビュー対象として可視化する。

### 6.3 実行手順

`--dry-run` が既定で、`--write` を明示したときだけファイルを書き換える。

```bash
# 1) 変更内容の確認（書込なし）
python scripts/reconcile_catalog_status.py

# 2) 適用 → スコア再計算 → 帳票再生成 → 検証
python scripts/reconcile_catalog_status.py --write
python scripts/score_catalog.py --write
python scripts/export_markdown.py
python scripts/validate_catalog.py   # 0 warning であること
```

`--write` は冪等（2回目以降は変更0件）。昇格すると `business_fit_score` の
`接続状態` 配点（`接続候補`=4 → `接続検証済`=7）と `priority` が変わるため、
**必ず `score_catalog.py --write` と `export_markdown.py` を続けて実行**する。

### 6.4 2026-12-08 の是正実績

| 項目                              | 件数 |
| --------------------------------- | ---- |
| `last_checked_at` 更新            | 30   |
| `接続候補` → `接続検証済` 昇格    | 17   |
| 検証結果なしで不変                | 20   |
| 降格候補（warning、自動適用なし） | 0    |

昇格後も `接続候補` に残る2件は、最新結果が `success` でないため昇格条件を満たさない
（`MLIT-REINFOLIB-LANDPRICE-001` = warning / `OSM-OVERPASS-001` = failure）。
## 7. 🕵️ 監査ログ項目 — `client_ip`（migration `20261207_09`）

ライフサイクル遷移を含む全ての変更操作は `record_audit` で `audit_log` に追記される（§2）。
「誰が」に加えて「どこから」を追跡できるよう、**クライアントIP**を記録する。

### カラム

| カラム      | 型      | NULL | 意味                                                                 |
| ----------- | ------- | ---- | -------------------------------------------------------------------- |
| `client_ip` | `text`  | 可   | リクエスト元IP。HTTP リクエスト外の監査（バッチ・seed）や移行前の行は NULL |

- migration: `migrations/versions/20261207_09_audit_client_ip.py`
  （`down_revision = 20260906_08`、additive な `ADD COLUMN`。既存行は NULL のまま）
- モデル: `db/models.py::AuditLog.client_ip` / 記録: `db/audit.py::record_audit(..., client_ip=...)`

### 値の決め方（信頼境界）

`client_ip` はレート制限と同じ `web/client_ip.py::resolve_client_ip` で解決する
（`web/api_v1.py::_client_ip` / `get_client_ip` 依存性）。

- 既定は **TCP peer** のアドレス（Tunnel 経由なら `127.0.0.1`）。
- `CATALOG_TRUST_CLOUDFLARE=1` かつ peer が loopback のときのみ
  `CF-Connecting-IP` を採用する（Cloudflare エッジが書くヘッダ）。
- `X-Forwarded-For` は **一切信用しない**（クライアントが偽装でき、レート制限の
  バケットを乗っ取れるため）。不正値は peer にフォールバックする（fail closed）。

### 記録される操作

`web/api_v1.py` の全監査呼び出し（13 箇所）が `client_ip` を渡す:
entry の create / update / delete / restore / workflow transition / lifecycle transition、
OpenAPI import、try-it、webhook の subscribe / update / unsubscribe / test、
admin のセッション一括失効。

> ℹ️ `web/auth.py` の login / logout 監査は本 migration の対象外（別途拡張候補）。

### 取り扱い（個人情報）

IP アドレスは個人情報に該当しうる。`audit_log` は追記専用で、参照は staff ロールに限定される
（`GET /api/v1/audit` / `export.csv`）。目的はセキュリティ調査（不正操作の送信元特定）に限り、
監査ログの保存期間・開示範囲は運用ポリシー（`docs/usage-policy.md`）に従う。

