#!/usr/bin/env bash
# Global Civil API Catalog の systemd user unit を登録・更新する。
#
# 使い方:
#   bash deploy/install-systemd-units.sh            # 登録/更新 + 有効化
#   bash deploy/install-systemd-units.sh --status   # 状態確認のみ（変更しない）
#   bash deploy/install-systemd-units.sh --remove   # 停止して削除
#
# 対象:
#   global-civil-api-catalog-web.service        WebUI (:49231)
#   global-civil-api-catalog-api.service        API v1 (:49232)
#   gc-api-catalog-cloudflared.service          Tunnel (api.mirai-dx-platform.com)
#   gc-api-catalog-mvp-cloudflared.service      Tunnel (MVP)
#   global-civil-api-catalog-db-backup.service  PostgreSQL 論理バックアップ
#   global-civil-api-catalog-db-backup.timer    上記の日次実行
#   global-civil-api-catalog-offsite-backup.service  別障害ドメインへの退避（rsync/rclone）
#   global-civil-api-catalog-offsite-backup.timer    上記の日次実行（04:10 JST）
#   global-civil-api-catalog-monitor.service    ヘルス/外形監視（Webhook通知）
#   global-civil-api-catalog-monitor.timer      上記の5分間隔実行
#   global-civil-api-catalog-watchdog.service   監視自体の死活監視（dead man's switch）
#   global-civil-api-catalog-watchdog.timer     上記の15分間隔実行
#   global-civil-api-catalog-restore-drill.service  月次復元訓練（スクラッチDB）
#   global-civil-api-catalog-restore-drill.timer    上記の月次実行（毎月1日 04:30 JST）
#   global-civil-api-catalog-alert@.service     OnFailure= から起動される通知用テンプレート
#
# 通知先は ~/.config/global-civil-api-catalog/monitor.conf（任意）に置く。
# 未設定でも監視は動作し、通知だけが行われない。
# オフサイト退避先の上書きは ~/.config/global-civil-api-catalog/offsite-backup.conf
# （任意。未設定なら /mnt/storage/backups-staging 配下へ退避）。
#
# 注意:
#   * api.service は %h/.config/global-civil-api-catalog/api.env を参照する。
#     実値はコミットしない（deploy/api.env.example から作成）。
#   * 本スクリプトは unit ファイルの配置と enable のみを行う。sudo は不要。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_SRC="${ROOT}/deploy"
UNIT_DST="${HOME}/.config/systemd/user"

# enable する unit（[Install] を持つものだけ）。
UNITS=(
  global-civil-api-catalog-web.service
  global-civil-api-catalog-api.service
  global-civil-api-catalog-db-backup.service
  global-civil-api-catalog-db-backup.timer
  global-civil-api-catalog-offsite-backup.service
  global-civil-api-catalog-offsite-backup.timer
  global-civil-api-catalog-monitor.service
  global-civil-api-catalog-monitor.timer
  global-civil-api-catalog-watchdog.service
  global-civil-api-catalog-watchdog.timer
  global-civil-api-catalog-restore-drill.service
  global-civil-api-catalog-restore-drill.timer
)

# 配置のみ行うテンプレート unit。enable しない（OnFailure= が都度起動する）。
TEMPLATES=(
  global-civil-api-catalog-alert@.service
)

ALL_UNITS=("${UNITS[@]}" "${TEMPLATES[@]}")

usage() { sed -n '2,34p' "${BASH_SOURCE[0]}"; }

status() {
  echo "== 配置済み unit =="
  for u in "${ALL_UNITS[@]}"; do
    if [[ -f "${UNIT_DST}/${u}" ]]; then
      echo "  [配置済] ${u}"
    else
      echo "  [未配置] ${u}"
    fi
  done
  echo
  echo "== 稼働状態 =="
  systemctl --user list-units --all --no-legend 2>/dev/null \
    | grep -E 'global-civil-api-catalog|gc-api-catalog' || echo "  (該当 unit なし)"
  echo
  echo "== タイマー =="
  systemctl --user list-timers --all --no-legend 2>/dev/null \
    | grep -E 'db-backup|monitor|offsite|watchdog|restore-drill' || echo "  (監視/バックアップタイマーなし)"
}

remove() {
  echo "停止して削除します..."
  # timer を先に止める（service が timer 起動中に再実行されないように）。
  for u in global-civil-api-catalog-watchdog.timer \
           global-civil-api-catalog-restore-drill.timer \
           global-civil-api-catalog-monitor.timer \
           global-civil-api-catalog-offsite-backup.timer \
           global-civil-api-catalog-db-backup.timer; do
    systemctl --user disable --now "${u}" 2>/dev/null || true
  done
  for u in "${ALL_UNITS[@]}"; do
    rm -f "${UNIT_DST}/${u}"
  done
  systemctl --user daemon-reload
  echo "完了。データ本体(/backups)は削除していません。"
}

install_units() {
  mkdir -p "${UNIT_DST}"
  for u in "${ALL_UNITS[@]}"; do
    if [[ ! -f "${UNIT_SRC}/${u}" ]]; then
      echo "ERROR: ${UNIT_SRC}/${u} がありません" >&2
      exit 1
    fi
    install -m 0644 "${UNIT_SRC}/${u}" "${UNIT_DST}/${u}"
    echo "配置: ${u}"
  done

  if [[ ! -f "${HOME}/.config/global-civil-api-catalog/api.env" ]]; then
    echo
    echo "警告: ~/.config/global-civil-api-catalog/api.env がありません。"
    echo "      deploy/api.env.example をコピーして CATALOG_DATABASE_URL を設定してください。"
    echo "      未設定の場合 api.service は起動直後に失敗します。"
  fi

  if [[ ! -f "${HOME}/.config/global-civil-api-catalog/monitor.conf" ]]; then
    echo
    echo "情報: ~/.config/global-civil-api-catalog/monitor.conf がありません。"
    echo "      監視は動作しますが、アラート通知は行われません（exit 0 / 通知なし）。"
    echo "      有効化するには deploy/monitor.conf.example をコピーし、"
    echo "      CATALOG_ALERT_WEBHOOK_URL を設定してください（chmod 600）。"
  fi

  if [[ ! -f "${HOME}/.config/global-civil-api-catalog/offsite-backup.conf" ]]; then
    echo
    echo "情報: ~/.config/global-civil-api-catalog/offsite-backup.conf がありません。"
    echo "      オフサイト退避は既定の /mnt/storage/backups-staging/global-civil-api-catalog"
    echo "      （別物理ディスク /dev/sda1）へ行われます。変更する場合は"
    echo "      deploy/offsite-backup.conf.example をコピーしてください（chmod 600）。"
  fi

  systemctl --user daemon-reload
  # enable は [Install] を持つ unit のみ。既に enable 済みでも冪等。
  for u in "${UNITS[@]}"; do
    systemctl --user enable "${u}" >/dev/null 2>&1 || true
  done
  systemctl --user restart global-civil-api-catalog-api.service || true
  # db-backup.timer は既に Lead が有効化済み。ここでは start のみ行い、
  # 二重 enable はしない（enable は上のループで冪等に処理済み）。
  systemctl --user start global-civil-api-catalog-db-backup.timer
  systemctl --user start global-civil-api-catalog-offsite-backup.timer
  systemctl --user start global-civil-api-catalog-monitor.timer
  # watchdog は状態ファイルが無いと初回に「heartbeat 失効」と誤認する。
  # 先に monitor を1回実行して last_run_at を作る（oneshot なので同期実行。
  # 監視が DEGRADED でも exit 1 を返すだけなので install は止めない）。
  systemctl --user start global-civil-api-catalog-monitor.service || true
  systemctl --user start global-civil-api-catalog-watchdog.timer
  systemctl --user start global-civil-api-catalog-restore-drill.timer
  echo
  echo "完了。状態:"
  status
}

case "${1:-}" in
  --status) status ;;
  --remove) remove ;;
  "") install_units ;;
  *) usage; exit 2 ;;
esac
