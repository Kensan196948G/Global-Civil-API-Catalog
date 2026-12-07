#!/usr/bin/env bash
# 障害対応訓練（IR Drill）— デモスタック専用
#
# 「検知 → 通知 → 復旧」が機能することを、本番を壊さずデモスタックで訓練する。
#
#   シナリオA: API 停止 → 外形監視が FAIL/DEGRADED を返す（検知）
#   シナリオB: API 復旧 → 外形監視が OK に戻る（復旧）
#   シナリオC: 通知先（webhook echo）停止時、通知は失敗するが
#              監視の exit code は健康状態だけで決まる（通知失敗で監視は壊れない）
#
# 安全弁:
#   * --target は demo（または 127.0.0.1 のデモポートURL）のみ。それ以外は拒否。
#   * 本番ポート（49231 / 49232 / 5432）が設定されていたら即拒否。
#   * 接続先は 127.0.0.1 固定。本番サービス・本番DBには一切触れない。
#
# 実行:
#   bash scripts/ir_drill.sh                       # デモスタックに訓練を実施
#   bash scripts/ir_drill.sh --dry-run             # 計画の表示のみ（何も停止しない）
#   bash scripts/ir_drill.sh --out reports/quality/2026-12-08-ir-drill.md
#
# ⚠️ 本番環境では実施しないこと（本番サービスを停止してしまう）。
#    本番の障害対応は docs/operations.md の手順と外形監視に従う。
set -uo pipefail

# 環境に HTTP_PROXY が設定されていても、loopback の実測はプロキシを通さない。
# （プロキシ経由だと「接続拒否」が 502 に化け、コンポーネント自体の挙動を測れない）
export no_proxy="127.0.0.1,localhost"
export NO_PROXY="$no_proxy"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${TMPDIR:-/tmp}/gc-api-catalog-demo"

WEB_PORT="${CATALOG_DEMO_WEB_PORT:-49331}"
API_PORT="${CATALOG_DEMO_API_PORT:-49332}"
ECHO_PORT="${CATALOG_DEMO_ECHO_PORT:-49339}"
DB_PORT="${CATALOG_DEMO_DB_PORT:-55435}"
DB_USER="catalog_demo"
DB_PASSWORD="catalog_demo_pw"
DB_NAME="catalog_demo"
DB_URL="postgresql+psycopg://${DB_USER}:${DB_PASSWORD}@127.0.0.1:${DB_PORT}/${DB_NAME}"

TARGET="demo"
OUT=""
DRY_RUN=0
MONITOR_JSON="$(mktemp)"
MONITOR_ERR="$(mktemp)"
RESULT_LINES=()
FAILED=0

usage() {
  sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

cleanup() {
  # 中断・失敗してもデモスタックを元の（起動済み）状態へ戻す。
  if ! curl -fsS -m 2 "http://127.0.0.1:${API_PORT}/api/v1/health" >/dev/null 2>&1; then
    start_api >/dev/null 2>&1 || true
  fi
  if ! curl -fsS -m 2 "http://127.0.0.1:${ECHO_PORT}/webhook-echo" >/dev/null 2>&1; then
    start_echo >/dev/null 2>&1 || true
  fi
  rm -f "$MONITOR_JSON" "$MONITOR_ERR"
}
trap cleanup EXIT

while [ $# -gt 0 ]; do
  case "$1" in
    --target) TARGET="${2:-}"; shift 2 ;;
    --out) OUT="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: 不明な引数: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# --------------------------------------------------------------------------- #
# 安全弁
# --------------------------------------------------------------------------- #
validate_target() {
  case "$TARGET" in
    demo) return 0 ;;
    "http://127.0.0.1:${WEB_PORT}"|"http://localhost:${WEB_PORT}"|\
    "http://127.0.0.1:${API_PORT}"|"http://localhost:${API_PORT}"|\
    "http://127.0.0.1:${ECHO_PORT}"|"http://localhost:${ECHO_PORT}") return 0 ;;
  esac
  echo "ERROR: --target は demo（または 127.0.0.1 のデモポートURL）のみです: $TARGET" >&2
  echo "       本番環境では障害訓練を実施しないでください（本番サービスを停止します）。" >&2
  return 2
}

for port in "$WEB_PORT" "$API_PORT" "$ECHO_PORT" "$DB_PORT"; do
  case "$port" in
    49231|49232|5432)
      echo "ERROR: 本番ポート ($port) が設定されています。デモスタックのみ訓練できます。" >&2
      exit 2
      ;;
    ''|*[!0-9]*)
      echo "ERROR: ポート番号が不正です: $port" >&2
      exit 2
      ;;
  esac
done

validate_target || exit 2

if [ "$DRY_RUN" -eq 1 ]; then
  cat <<EOF
IR Drill plan (dry-run: 何も停止しません)
  target:   demo (web ${WEB_PORT} / api ${API_PORT} / echo ${ECHO_PORT} / db ${DB_PORT})
  scenario A: API 停止 → monitor_health --local-url http://127.0.0.1:${API_PORT} が FAIL を返すまで計測
  scenario B: API 復旧 → monitor_health が OK に戻るまで計測
  scenario C: echo 停止 → API 異常時に通知は失敗するが exit code は 1（健康状態）
               echo 停止のまま API 正常 → exit code は 0
  output:   ${OUT:-reports/quality/$(date +%F)-ir-drill.md}
EOF
  exit 0
fi

mkdir -p "$LOG_DIR"
cd "$ROOT"

if [ -z "$OUT" ]; then
  OUT="reports/quality/$(date +%F)-ir-drill.md"
fi
mkdir -p "$(dirname "$OUT")"

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
now_iso() { date '+%Y-%m-%d %H:%M:%S%z'; }
now_epoch() { date +%s.%N; }
elapsed() { python3 -c "import sys; print(f'{float(sys.argv[2]) - float(sys.argv[1]):.2f}')" "$1" "$2"; }

http_ok() { curl -fsS -m 3 -o /dev/null "$1" >/dev/null 2>&1; }

api_healthy() { http_ok "http://127.0.0.1:${API_PORT}/api/v1/health"; }
echo_healthy() { http_ok "http://127.0.0.1:${ECHO_PORT}/webhook-echo"; }
web_healthy() { http_ok "http://127.0.0.1:${WEB_PORT}/api/health"; }

stop_pidfile() {
  local pidfile="$1"
  if [ -f "$pidfile" ]; then
    local pid
    pid="$(cat "$pidfile")"
    kill "$pid" 2>/dev/null || true
    rm -f "$pidfile"
  fi
}

start_api() {
  CATALOG_DATABASE_URL="$DB_URL" \
  CATALOG_AUTH_MODE=local \
  CATALOG_BASE_URL="http://127.0.0.1:${WEB_PORT}" \
  CATALOG_AUTH_BYPASS="${CATALOG_AUTH_BYPASS:-true}" \
  CATALOG_AUTH_BYPASS_ROLES="${CATALOG_AUTH_BYPASS_ROLES:-Catalog.Viewer}" \
  nohup python3 -m uvicorn web.api_v1:app --host 127.0.0.1 --port "$API_PORT" \
    >"$LOG_DIR/api.log" 2>&1 &
  echo $! >"$LOG_DIR/api.pid"
}

start_echo() {
  nohup python3 scripts/demo_webhook_echo.py --port "$ECHO_PORT" \
    >"$LOG_DIR/echo.log" 2>&1 &
  echo $! >"$LOG_DIR/echo.pid"
}

# 外形監視を 1 回実行し、JSON と exit code を残す。
# 引数: [$1=alert URL or ""] [$2=timeout sec]
run_monitor() {
  local alert_url="${1:-}"
  local timeout_s="${2:-3}"
  : >"$MONITOR_JSON"
  if [ -n "$alert_url" ]; then
    CATALOG_ALERT_WEBHOOK_URL="$alert_url" \
      python3 scripts/monitor_health.py \
        --local-url "http://127.0.0.1:${API_PORT}" --no-public \
        --timeout "$timeout_s" --json >"$MONITOR_JSON" 2>"$MONITOR_ERR"
  else
    python3 scripts/monitor_health.py \
      --local-url "http://127.0.0.1:${API_PORT}" --no-public \
      --timeout "$timeout_s" --json >"$MONITOR_JSON" 2>"$MONITOR_ERR"
  fi
  return $?
}

# JSON から1フィールドを取り出す。パスは "alert.ok" のようにドット区切り。
json_field() {
  python3 - "$MONITOR_JSON" "$1" <<'PY'
import json
import sys

path = sys.argv[2].split(".")
with open(sys.argv[1], encoding="utf-8") as handle:
    value = json.load(handle)
for key in path:
    if isinstance(value, dict) and key in value:
        value = value[key]
    else:
        value = None
        break
if isinstance(value, bool):
    print("true" if value else "false")
elif value is None:
    print("null")
else:
    print(value)
PY
}

add_result() {
  # scenario | status | seconds | detail
  RESULT_LINES+=("| $1 | $2 | $3 | $4 |")
}

# 監視が rc != 0 を返すまでポーリングし、最初の失敗までの秒数を返す。
poll_until_fail() {
  local timeout_s="$1"
  local started="$2"
  local deadline=$((SECONDS + timeout_s))
  while [ "$SECONDS" -lt "$deadline" ]; do
    run_monitor "" 2
    if [ $? -ne 0 ]; then
      elapsed "$started" "$(now_epoch)"
      return 0
    fi
    sleep 0.2
  done
  return 1
}

poll_until_ok() {
  local timeout_s="$1"
  local started="$2"
  local deadline=$((SECONDS + timeout_s))
  while [ "$SECONDS" -lt "$deadline" ]; do
    run_monitor "" 2
    if [ $? -eq 0 ]; then
      elapsed "$started" "$(now_epoch)"
      return 0
    fi
    sleep 0.2
  done
  return 1
}

# --------------------------------------------------------------------------- #
# preflight
# --------------------------------------------------------------------------- #
echo "=== IR Drill: preflight ==="
preflight_failed=0
web_healthy || { echo "  NG: web ${WEB_PORT} が応答しません"; preflight_failed=1; }
api_healthy || { echo "  NG: api ${API_PORT} が応答しません"; preflight_failed=1; }
echo_healthy || { echo "  NG: echo ${ECHO_PORT} が応答しません"; preflight_failed=1; }
if [ "$preflight_failed" -ne 0 ]; then
  echo "ERROR: デモスタックが起動していません。先に次を実行してください:" >&2
  echo "  bash scripts/run_demo_stack.sh start" >&2
  exit 1
fi
echo "  OK: web/api/echo すべて応答"

# --------------------------------------------------------------------------- #
# シナリオA: API 停止 → 検知
# --------------------------------------------------------------------------- #
echo "=== シナリオA: API 停止 → 検知 ==="
A_START="$(now_iso)"
STOP_STARTED="$(now_epoch)"
stop_pidfile "$LOG_DIR/api.pid"
# ポートが閉じるまで待つ（kill 完了を確定させる）。
for _ in $(seq 1 50); do
  api_healthy || break
  sleep 0.1
done
A_STOPPED_EPOCH="$(now_epoch)"
A_STOP_S="$(elapsed "$STOP_STARTED" "$A_STOPPED_EPOCH")"

if A_DETECT_S="$(poll_until_fail 30 "$STOP_STARTED")"; then
  A_STATUS="$(json_field status)"
  A_RC=1
  add_result "A: API停止→検知" "PASS" "$A_DETECT_S" "monitor status=${A_STATUS} exit=${A_RC}"
  echo "  PASS: ${A_DETECT_S}s で検知（status=${A_STATUS}）"
else
  A_STATUS="$(json_field status)"
  FAILED=1
  add_result "A: API停止→検知" "FAIL" "-" "30秒以内に FAIL を検知できず status=${A_STATUS}"
  echo "  FAIL: 30秒以内に検知できませんでした"
fi

# --------------------------------------------------------------------------- #
# シナリオC: 通知先停止（API 異常のまま）
# --------------------------------------------------------------------------- #
echo "=== シナリオC: 通知先(echo)停止中の通知失敗 ==="
C_START="$(now_iso)"
stop_pidfile "$LOG_DIR/echo.pid"
for _ in $(seq 1 50); do
  echo_healthy || break
  sleep 0.1
done
C_ALERT_URL="http://127.0.0.1:${ECHO_PORT}/webhook-echo"
run_monitor "$C_ALERT_URL" 3
C_RC=$?
C_STATUS="$(json_field status)"
C_ATTEMPTED="$(json_field alert.attempted)"
C_ALERT_OK="$(json_field alert.ok)"
C_ALERT_ERR="$(json_field alert.error)"
C_ALERT_ERR="$(printf '%s' "$C_ALERT_ERR" | cut -c1-80)"
if [ "$C_RC" -eq 1 ] && [ "$C_ATTEMPTED" = "true" ] && [ "$C_ALERT_OK" = "false" ]; then
  add_result "C: 通知先停止（API異常）" "PASS" "-" "通知失敗(attempted=true,ok=false)でも exit=1（健康状態のみ）"
  echo "  PASS: 通知は失敗（${C_ALERT_ERR}）したが exit=1 のまま"
else
  FAILED=1
  add_result "C: 通知先停止（API異常）" "FAIL" "-" "exit=${C_RC} attempted=${C_ATTEMPTED} ok=${C_ALERT_OK}"
  echo "  FAIL: 想定と異なる（exit=${C_RC} attempted=${C_ATTEMPTED} ok=${C_ALERT_OK}）"
fi

# --------------------------------------------------------------------------- #
# シナリオB: API 復旧 → OK
# --------------------------------------------------------------------------- #
echo "=== シナリオB: API 復旧 → OK ==="
B_START="$(now_iso)"
RECOVERY_STARTED="$(now_epoch)"
start_api
# health が 200 を返すまで待つ（起動完了）。
B_HEALTH_OK=0
for _ in $(seq 1 300); do
  if api_healthy; then B_HEALTH_OK=1; break; fi
  sleep 0.1
done
if [ "$B_HEALTH_OK" -eq 1 ]; then
  if B_RECOVER_S="$(poll_until_ok 30 "$RECOVERY_STARTED")"; then
    B_STATUS="$(json_field status)"
    add_result "B: API復旧→OK" "PASS" "$B_RECOVER_S" "monitor status=${B_STATUS} exit=0"
    echo "  PASS: ${B_RECOVER_S}s で OK に復帰"
  else
    FAILED=1
    add_result "B: API復旧→OK" "FAIL" "-" "30秒以内に OK に戻らず"
    echo "  FAIL: 30秒以内に OK に戻りませんでした"
  fi
else
  FAILED=1
  add_result "B: API復旧→OK" "FAIL" "-" "API が 30 秒以内に起動しなかった"
  echo "  FAIL: API が起動しませんでした（$LOG_DIR/api.log を確認）"
fi

# --------------------------------------------------------------------------- #
# シナリオC（追加）: 通知先停止のまま API 正常 → exit 0
# --------------------------------------------------------------------------- #
echo "=== シナリオC(2): 通知先停止のまま API 正常 ==="
run_monitor "$C_ALERT_URL" 3
C2_RC=$?
C2_STATUS="$(json_field status)"
if [ "$C2_RC" -eq 0 ] && [ "$C2_STATUS" = "OK" ]; then
  add_result "C(2): 通知先停止（API正常）" "PASS" "-" "通知不要のため exit=0（status=OK）"
  echo "  PASS: 健康なら通知先停止でも exit=0"
else
  FAILED=1
  add_result "C(2): 通知先停止（API正常）" "FAIL" "-" "exit=${C2_RC} status=${C2_STATUS}"
  echo "  FAIL: 想定と異なる（exit=${C2_RC} status=${C2_STATUS}）"
fi

# 後片付け: echo を再起動し、webhook が復旧したことを確認する。
start_echo
ECHO_RESTORED="no"
for _ in $(seq 1 100); do
  if echo_healthy; then ECHO_RESTORED="yes"; break; fi
  sleep 0.1
done

# --------------------------------------------------------------------------- #
# Markdown 出力
# --------------------------------------------------------------------------- #
RUN_AT="$(now_iso)"
{
  echo "# 🚨 障害対応訓練（IR Drill）記録"
  echo
  echo "> デモスタック専用の訓練。**本番サービス・本番DBには触れていない**。"
  echo "> 本番環境では実施しないこと（[運用メモ](../docs/operations.md) の「障害対応訓練」参照）。"
  echo
  echo "- 実行日時: ${RUN_AT}"
  echo "- 対象: demo stack（web ${WEB_PORT} / api ${API_PORT} / echo ${ECHO_PORT} / db ${DB_PORT}）"
  echo "- 実行: \`bash scripts/ir_drill.sh\`"
  echo "- 監視: \`scripts/monitor_health.py --local-url http://127.0.0.1:${API_PORT} --no-public --json\`"
  echo "- ホスト: $(uname -sr) / Python $(python3 -c 'import platform; print(platform.python_version())')"
  echo "- 通知経路: loopback は \`no_proxy\` で除外し、環境の HTTP_PROXY に依存しない実測とした"
  echo
  echo "## 結果サマリ"
  echo
  echo "| シナリオ | 判定 | 検知/復旧までの秒数 | 詳細 |"
  echo "| --- | --- | --- | --- |"
  for line in "${RESULT_LINES[@]}"; do echo "$line"; done
  echo
  echo "## シナリオA: API 停止 → 検知"
  echo
  echo "- 実施: ${A_START}"
  echo "- 停止完了まで: ${A_STOP_S}s"
  echo "- 検知まで: ${A_DETECT_S:-"-"}s（停止操作から FAIL を返すまで）"
  echo "- 監視 status: \`${A_STATUS}\`"
  echo
  echo "## シナリオC: 通知先（webhook echo）停止"
  echo
  echo "- 実施: ${C_START}"
  echo "- 通知先: \`${C_ALERT_URL}\`（停止中）"
  echo "- API 異常時の監視: exit=${C_RC} / status=\`${C_STATUS}\` / alert.attempted=${C_ATTEMPTED} / alert.ok=${C_ALERT_OK}"
  echo "- 通知エラー: \`${C_ALERT_ERR}\`"
  echo "- 判定根拠: **通知が失敗しても exit code は健康状態のみで決まる**（通知失敗は監視結果を変えない）"
  echo "- API 正常時: exit=${C2_RC} / status=\`${C2_STATUS}\`（通知不要のため exit=0）"
  echo
  echo "## シナリオB: API 復旧 → OK"
  echo
  echo "- 実施: ${B_START}"
  echo "- 復旧（health 200 + 監視 OK）まで: ${B_RECOVER_S:-"-"}s"
  echo "- 監視 status: \`${B_STATUS:-"-"}\`"
  echo
  echo "## 復旧確認"
  echo
  echo "- webhook echo 再起動: ${ECHO_RESTORED}"
  echo "- api health: $(api_healthy && echo OK || echo NG)"
  echo "- web health: $(web_healthy && echo OK || echo NG)"
  echo
  echo "## 訓練の前提"
  echo
  echo "- 対象はデモスタックのみ。本番 systemd・本番DB・Neon には触れていない。"
  echo "- 実施順は A（停止→検知）→ C（通知先停止）→ B（復旧→OK）→ C(2)（健康時の exit）。"
  echo "  C を B より先に置くのは、通知が発生する異常状態（API 停止中）で通知先停止を検証するため。"
  echo "- 人手のエスカレーション（当番への連絡・判断）は含まない。自動検知と通知の経路のみを検証した。"
  echo
  echo "## 気づき・改善点"
  echo
  echo "1. **検知は監視の実行間隔に依存する。** 本番は 5 分間隔（\`deploy/global-civil-api-catalog-monitor.timer\`）"
  echo "   のため、実際の検知は最大 5 分 + 通知遅延。今回の実測は「プローブ自体の検知速度」であり、"
  echo "   本番の検知時間ではない。可用性 99.5%/月（許容 3 時間 39 分）に対し、5 分の検知遅延は"
  echo "   月 43 回で許容を超える。断続障害が続く場合は timer 間隔の短縮を検討する。"
  echo "2. **通知と監視の責務分離は機能している。** 通知先が落ちても exit code は健康状態のみで決まる。"
  echo "   ただし通知失敗は stderr の \`ALERT: 通知失敗\` にしか出ないため、**通知経路自体の死活監視が別途必要**。"
  echo "   改善案: 通知失敗時の二次チャネルへのフォールバック、または通知失敗のメトリクス化。"
  echo "3. **復旧は health 200 + 監視 OK まで ${B_RECOVER_S:-?}s。** これは uvicorn の手動コールドスタート実測であり、"
  echo "   本番 RTO 2h には人手の判断・復元作業が含まれる。RTO の実測は復旧訓練（\`docs/backup-restore.md\` §4）で行う。"
  echo "4. **訓練後の自動復旧（cleanup）を実装済み。** 中断・失敗してもデモスタックを壊さない。"
  echo "5. **本番ではこのスクリプトを実行しない。** API を停止するため。本番の障害対応は"
  echo "   \`docs/operations.md\` の「障害対応訓練」節と monitoring 手順に従う。"
  echo
  if [ "$FAILED" -ne 0 ]; then
    echo "## 総合判定: ❌ FAIL（上記の FAIL シナリオを確認）"
    echo
  else
    echo "## 総合判定: ✅ PASS（A/B/C すべて成立）"
    echo
  fi
} >"$OUT"

trap - EXIT
rm -f "$MONITOR_JSON" "$MONITOR_ERR"

echo ""
echo "=== 結果 ==="
for line in "${RESULT_LINES[@]}"; do echo "$line"; done
echo "記録: ${OUT}"

if [ "$FAILED" -ne 0 ]; then
  exit 1
fi
exit 0
