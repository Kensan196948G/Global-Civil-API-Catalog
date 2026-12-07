# 未検証レコードのトリアージ

- 台帳: 50 件 / 検証済み: 30 件 / 未検証: 20 件
- ready: 0 / blocked_by_status: 18 / needs_endpoint: 0 / reserved: 2

## ready（次回の検証で実行可能）

| ID | 状態 | endpoint | 公式URL | 次のアクション |
| --- | --- | --- | --- | --- |

## blocked_by_status（ステータス判断が必要）

| ID | 状態 | endpoint | 公式URL | 次のアクション |
| --- | --- | --- | --- | --- |
| `JCG-UMISHIRU-001` | 調査中 | あり | https://www.msil.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `JMA-EARTHQUAKE-001` | 調査中 | あり | https://www.jma.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `JMA-TYPHOON-001` | 調査中 | あり | https://www.jma.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-REINFOLIB-CITYPLAN-001` | 調査中 | あり | https://www.reinfolib.mlit.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-REINFOLIB-LANDPRICE-LOCAL-001` | 調査中 | あり | https://www.reinfolib.mlit.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-REINFOLIB-MEDICAL-001` | 調査中 | あり | https://www.reinfolib.mlit.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-REINFOLIB-SCHOOL-001` | 調査中 | あり | https://www.reinfolib.mlit.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-REINFOLIB-TRADE-001` | 調査中 | あり | https://www.reinfolib.mlit.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-RIVER-DISASTER-001` | 調査中 | あり | https://www.river.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-WATER-FLOW-001` | 調査中 | あり | https://www1.river.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-WATER-LEVEL-001` | 調査中 | あり | https://www1.river.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MLIT-WATER-RAIN-001` | 調査中 | あり | https://www1.river.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `MOE-AIR-POLLUTION-001` | 調査中 | あり | https://soramame.env.go.jp/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `NOWPHAS-WAVE-001` | 調査中 | あり | https://www.mlit.go.jp/kowan/nowphas/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `OPENAQ-API-001` | 調査中 | あり | https://openaq.org/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `OPENTOPOGRAPHY-API-001` | 調査中 | あり | https://opentopography.org/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `OSM-TILE-001` | 調査中 | あり | https://www.openstreetmap.org/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |
| `OVERTURE-MAPS-001` | 調査中 | あり | https://overturemaps.org/ | 検証対象に含めるかステータスを決める（run_verification は接続候補等のみ対象） |

## needs_endpoint（エンドポイント調査が必要）

| ID | 状態 | endpoint | 公式URL | 次のアクション |
| --- | --- | --- | --- | --- |

## reserved（意図的な保留）

| ID | 状態 | endpoint | 公式URL | 次のアクション |
| --- | --- | --- | --- | --- |
| `NASA-FIRMS-001` | 保留 | あり | https://firms.modaps.eosdis.nasa.gov/ | 保留理由を見直す（解除する場合のみ検証対象へ） |
| `NOAA-CDO-001` | 保留 | あり | https://www.ncei.noaa.gov/cdo-web/ | 保留理由を見直す（解除する場合のみ検証対象へ） |
