#!/usr/bin/env bash
# DB ダンプをオフサイト（別物理ディスク / オブジェクトストレージ）へ退避する。
#
# 使い方:
#   scripts/backup_offsite.sh [--dry-run] [--help]
#
# 環境変数:
#   CATALOG_OFFSITE_TARGET  転送先。次の2形式のみ。
#                             local:/abs/path     rsync でミラー（別ディスク等）
#                             rclone:<remote>:<p> rclone でコピー（S3 等）
#                           既定: local:/mnt/storage/backups-staging/global-civil-api-catalog
#                           明示的に空にした場合は設定エラー（誤って既定へ送らない）。
#   CATALOG_BACKUP_DIR      転送元（既定 ~/backups/global-civil-api-catalog）
#   CATALOG_PG_BINDIR       pg_restore を探すディレクトリ
#                           （既定 /usr/lib/postgresql/16/bin。サーバと同一メジャー）
#
# 終了コード:
#   0 転送・検証とも成功
#   1 転送失敗 / sha256 不一致 / アーカイブ検証失敗 / ソース破損
#   2 引数・設定エラー（scheme 不正、転送先未設定、パス不正）
#
# 設計方針:
#   * 保存先が同一ホスト内だと、ホスト障害でバックアップごと失われる。
#     本スクリプトは「別の障害ドメイン」へコピーを作るための最小機構。
#   * 転送して終わりにしない。**転送先から読み戻して sha256 を再計算**し、
#     `pg_restore --list` が通ることを確認する（「コピーできた」は PASS ではない）。
#   * ソースの `.sha256` sidecar と実ファイルの sha256 を突き合わせ、破損した
#     dump をオフサイトへ伝播させない。
#   * `--dry-run` は転送も転送先検証も行わない（リモートへ一切触らない）。
#     ソースの存在・sidecar 整合・実行予定コマンドの表示まで。
#   * 世代は削除しない（転送元にある dump を追加コピーするだけ）。
#
# セキュリティ: Webhook 等の秘密は扱わない。転送先パスのみ。
set -euo pipefail

DEFAULT_TARGET="local:/mnt/storage/backups-staging/global-civil-api-catalog"
BACKUP_DIR="${CATALOG_BACKUP_DIR:-${HOME}/backups/global-civil-api-catalog}"
# `:-` ではなく `-` を使う。明示的な空文字は「設定ミス」として弾く。
TARGET="${CATALOG_OFFSITE_TARGET-${DEFAULT_TARGET}}"
PG_BINDIR="${CATALOG_PG_BINDIR:-/usr/lib/postgresql/16/bin}"
PG_RESTORE="${PG_BINDIR}/pg_restore"

DRY_RUN=0
TMP_FILE=""

usage() {
  sed -n '2,34p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

cleanup() {
  if [[ -n "${TMP_FILE}" ]]; then
    rm -f "${TMP_FILE}"
  fi
}
trap cleanup EXIT

log() { printf '[offsite] %s\n' "$*"; }
err() { printf 'ERROR: %s\n' "$*" >&2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --help | -h)
      usage
      exit 0
      ;;
    *)
      err "unknown argument: $1（--help を参照）"
      exit 2
      ;;
  esac
done

# --- 転送先の解析 ---------------------------------------------------------
if [[ -z "${TARGET}" ]]; then
  err "CATALOG_OFFSITE_TARGET が空です。local:/abs/path または rclone:<remote>:<path> を指定してください"
  exit 2
fi

case "${TARGET}" in
  local:*)
    KIND=local
    DEST="${TARGET#local:}"
    if [[ "${DEST}" != /* ]]; then
      err "local: の転送先は絶対パスで指定してください: ${DEST}"
      exit 2
    fi
    DEST="${DEST%/}"
    ;;
  rclone:*)
    KIND=rclone
    DEST="${TARGET#rclone:}"
    if [[ "${DEST}" != *:* ]]; then
      err "rclone: の転送先は <remote>:<path> 形式で指定してください: ${DEST}"
      exit 2
    fi
    ;;
  *)
    err "CATALOG_OFFSITE_TARGET の scheme が不正です: ${TARGET}（local: または rclone: のみ）"
    exit 2
    ;;
esac

# --- 転送元の解決 ---------------------------------------------------------
if [[ ! -d "${BACKUP_DIR}" ]]; then
  err "バックアップディレクトリがありません: ${BACKUP_DIR}"
  exit 1
fi

latest_dump_name() {
  find "${BACKUP_DIR}" -maxdepth 1 -type f -name 'gcac-*.dump' -printf '%f\n' 2>/dev/null \
    | grep -E '^gcac-[0-9]{8}-[0-9]{6}\.dump$' \
    | sort -r \
    | head -n 1
}

DUMP_NAME="$(latest_dump_name)" || DUMP_NAME=""
if [[ -z "${DUMP_NAME}" ]]; then
  err "gcac-YYYYMMDD-HHMMSS.dump が見つかりません: ${BACKUP_DIR}"
  exit 1
fi
DUMP="${BACKUP_DIR}/${DUMP_NAME}"
SIDECAR="${DUMP}.sha256"

if [[ ! -x "${PG_RESTORE}" ]]; then
  err "pg_restore が見つかりません: ${PG_RESTORE}（CATALOG_PG_BINDIR を確認）"
  exit 1
fi

sha256_local() {
  sha256sum -- "$1" | awk '{print $1}'
}

# 転送先から読み戻してハッシュを取る。バックエンドの hash 対応に依存せず、
# 実際に保存されたバイト列を検証する（rclone cat は全バックエンドで動く）。
sha256_remote() {
  rclone cat "$1" | sha256sum | awk '{print $1}'
}

SRC_SHA="$(sha256_local "${DUMP}")"
if [[ -f "${SIDECAR}" ]]; then
  RECORDED_SHA="$(awk '{print $1}' "${SIDECAR}" | head -n 1)"
  if [[ "${RECORDED_SHA}" != "${SRC_SHA}" ]]; then
    err "ソース dump が sidecar と一致しません（破損の疑い）: ${DUMP}"
    err "  sidecar=${RECORDED_SHA} actual=${SRC_SHA}"
    exit 1
  fi
else
  printf 'WARN: sidecar (.sha256) がありません。実ファイルの sha256 を正として続行します: %s\n' \
    "${DUMP}" >&2
fi

SIZE_BYTES="$(stat -c %s "${DUMP}")"

# --- dry-run --------------------------------------------------------------
if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "DRY-RUN: 転送も転送先検証も行いません"
  log "  source : ${DUMP} (${SIZE_BYTES} bytes, sha256=${SRC_SHA})"
  log "  target : ${TARGET}"
  if [[ "${KIND}" == "local" ]]; then
    log "  command: rsync -a -- ${BACKUP_DIR}/ ${DEST}/"
    log "  verify : sha256sum ${DEST}/${DUMP_NAME}; ${PG_RESTORE} --list ${DEST}/${DUMP_NAME}"
  else
    log "  command: rclone copy ${BACKUP_DIR} ${DEST}"
    log "  verify : rclone cat ${DEST%/}/${DUMP_NAME} | sha256sum; ${PG_RESTORE} --list <一時ファイル>"
  fi
  exit 0
fi

# --- 転送 -----------------------------------------------------------------
log "転送開始: ${DUMP_NAME} (${SIZE_BYTES} bytes) -> ${TARGET}"
case "${KIND}" in
  local)
    if ! mkdir -p "${DEST}"; then
      err "転送先ディレクトリを作成できません: ${DEST}"
      exit 1
    fi
    if ! rsync -a -- "${BACKUP_DIR}/" "${DEST}/"; then
      err "rsync に失敗しました: ${BACKUP_DIR}/ -> ${DEST}/"
      exit 1
    fi
    DEST_FILE="${DEST}/${DUMP_NAME}"
    ;;
  rclone)
    if ! rclone copy "${BACKUP_DIR}" "${DEST}"; then
      err "rclone copy に失敗しました: ${BACKUP_DIR} -> ${DEST}"
      exit 1
    fi
    DEST_FILE="${DEST%/}/${DUMP_NAME}"
    ;;
esac

# --- 転送先で sha256 を再計算 ---------------------------------------------
if [[ "${KIND}" == "local" ]]; then
  if [[ ! -f "${DEST_FILE}" ]]; then
    err "転送先に dump がありません: ${DEST_FILE}"
    exit 1
  fi
  DEST_SHA="$(sha256_local "${DEST_FILE}")"
else
  DEST_SHA="$(sha256_remote "${DEST_FILE}")"
fi

if [[ "${DEST_SHA}" != "${SRC_SHA}" ]]; then
  err "sha256 不一致: 転送が壊れています（source=${SRC_SHA} destination=${DEST_SHA}）"
  exit 1
fi
log "  sha256 一致: ${SRC_SHA}"

# --- 転送先アーカイブの可読性検証 -----------------------------------------
if [[ "${KIND}" == "local" ]]; then
  CHECK_FILE="${DEST_FILE}"
else
  TMP_FILE="$(mktemp)"
  if ! rclone copyto "${DEST_FILE}" "${TMP_FILE}"; then
    err "転送先から検証用にコピーできません: ${DEST_FILE}"
    exit 1
  fi
  CHECK_FILE="${TMP_FILE}"
fi

if ! LIST_OUTPUT="$("${PG_RESTORE}" --list "${CHECK_FILE}" 2>&1)"; then
  err "転送先 dump を pg_restore --list で読めません: ${DEST_FILE}"
  printf '%s\n' "${LIST_OUTPUT}" >&2
  exit 1
fi
TABLE_COUNT="$(printf '%s\n' "${LIST_OUTPUT}" | grep -c ' TABLE DATA ' || true)"
if [[ "${TABLE_COUNT}" -eq 0 ]]; then
  printf 'WARN: TABLE DATA エントリが 0 件です（空DBの dump でなければ異常）\n' >&2
fi

log "OK: オフサイト退避完了"
log "  source : ${DUMP}"
log "  target : ${TARGET}"
log "  sha256 : 一致"
log "  archive: ${TABLE_COUNT} table data entr(ies) readable (pg_restore --list)"
