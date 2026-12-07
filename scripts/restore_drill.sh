#!/usr/bin/env bash
# 最新の DB ダンプをスクラッチDBへ復元し、主要テーブルの件数一致を確認する。
#
# 使い方:
#   scripts/restore_drill.sh [--dump FILE] [--scratch-db NAME] [--keep] [--dry-run]
#
# 環境変数:
#   CATALOG_BACKUP_DIR        dump の場所（既定 ~/backups/global-civil-api-catalog）
#   CATALOG_DRILL_SOURCE_DB   件数の比較元＝本番DB（既定 global_civil_api_catalog）
#   CATALOG_DRILL_DB          スクラッチDB名（既定 gcac_restore_drill）
#   CATALOG_PG_SOCKET         Unix ソケットのディレクトリ（既定 /var/run/postgresql）
#   CATALOG_PG_BINDIR         psql/pg_restore/createdb/dropdb の場所
#                             （既定 /usr/lib/postgresql/16/bin。サーバと同一メジャー）
#
# 安全弁:
#   * スクラッチDB名は **`gcac_restore` で始まる必要がある**（誤爆防止）。
#   * スクラッチDB名が本番DB名と同一なら exit 2。
#   * 本番DBへは `count(*)` / `alembic_version` の読み取りしか行わない。
#   * 失敗時はスクラッチDBを残す（調査用）。成功時は削除する（--keep で保持）。
#
# 終了コード:
#   0 復元成功・全テーブル件数一致
#   1 復元失敗 / 件数不一致 / dump 不在・破損
#   2 引数・設定エラー
set -euo pipefail

BACKUP_DIR="${CATALOG_BACKUP_DIR:-${HOME}/backups/global-civil-api-catalog}"
SOURCE_DB="${CATALOG_DRILL_SOURCE_DB:-global_civil_api_catalog}"
SCRATCH_DB="${CATALOG_DRILL_DB:-gcac_restore_drill}"
SOCKET_DIR="${CATALOG_PG_SOCKET:-/var/run/postgresql}"
PG_BINDIR="${CATALOG_PG_BINDIR:-/usr/lib/postgresql/16/bin}"
PG_RESTORE="${PG_BINDIR}/pg_restore"
PSQL="${PG_BINDIR}/psql"
CREATEDB="${PG_BINDIR}/createdb"
DROPDB="${PG_BINDIR}/dropdb"

KEEP=0
DRY_RUN=0
DUMP_OVERRIDE=""
DUMP=""

usage() {
  sed -n '2,27p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

log() { printf '[drill] %s\n' "$*"; }
err() { printf 'ERROR: %s\n' "$*" >&2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dump)
      [[ $# -ge 2 ]] || { err "--dump には値が必要です"; exit 2; }
      DUMP_OVERRIDE="$2"
      shift 2
      ;;
    --scratch-db)
      [[ $# -ge 2 ]] || { err "--scratch-db には値が必要です"; exit 2; }
      SCRATCH_DB="$2"
      shift 2
      ;;
    --keep)
      KEEP=1
      shift
      ;;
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

# --- 安全弁 ---------------------------------------------------------------
if [[ "${SCRATCH_DB}" != gcac_restore* ]]; then
  err "スクラッチDB名は gcac_restore で始めてください（誤爆防止）: ${SCRATCH_DB}"
  exit 2
fi
if [[ "${SCRATCH_DB}" == "${SOURCE_DB}" ]]; then
  err "スクラッチDB名が本番DB名と同一です: ${SCRATCH_DB}"
  exit 2
fi
if [[ -z "${SOURCE_DB}" ]]; then
  err "比較元DB名が空です"
  exit 2
fi

for tool in "${PG_RESTORE}" "${PSQL}" "${CREATEDB}" "${DROPDB}"; do
  if [[ ! -x "${tool}" ]]; then
    err "必要なコマンドが見つかりません: ${tool}（CATALOG_PG_BINDIR を確認）"
    exit 1
  fi
done

latest_dump_name() {
  find "${BACKUP_DIR}" -maxdepth 1 -type f -name 'gcac-*.dump' -printf '%f\n' 2>/dev/null \
    | grep -E '^gcac-[0-9]{8}-[0-9]{6}\.dump$' \
    | sort -r \
    | head -n 1
}

if [[ -n "${DUMP_OVERRIDE}" ]]; then
  DUMP="${DUMP_OVERRIDE}"
else
  DUMP_NAME="$(latest_dump_name)" || DUMP_NAME=""
  if [[ -z "${DUMP_NAME}" ]]; then
    err "gcac-YYYYMMDD-HHMMSS.dump が見つかりません: ${BACKUP_DIR}"
    exit 1
  fi
  DUMP="${BACKUP_DIR}/${DUMP_NAME}"
fi
if [[ ! -f "${DUMP}" ]]; then
  err "dump がありません: ${DUMP}"
  exit 1
fi

# 復元前アーカイブの可読性は常に確認する（dry-run でも読み取りのみ）。
if ! LIST_OUTPUT="$("${PG_RESTORE}" --list "${DUMP}" 2>&1)"; then
  err "pg_restore --list で dump を読めません: ${DUMP}"
  printf '%s\n' "${LIST_OUTPUT}" >&2
  exit 1
fi
ARCHIVE_TABLES="$(printf '%s\n' "${LIST_OUTPUT}" | grep -c ' TABLE DATA ' || true)"

# --- dry-run --------------------------------------------------------------
if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "DRY-RUN: スクラッチDBは作成・変更しません"
  log "  dump       : ${DUMP} (${ARCHIVE_TABLES} table data entries)"
  log "  source db  : ${SOURCE_DB}"
  log "  scratch db : ${SCRATCH_DB}"
  log "  commands   : ${DROPDB} -h ${SOCKET_DIR} --if-exists ${SCRATCH_DB}"
  log "               ${CREATEDB} -h ${SOCKET_DIR} ${SCRATCH_DB}"
  log "               ${PG_RESTORE} --no-owner --no-privileges --exit-on-error --host ${SOCKET_DIR} --dbname ${SCRATCH_DB} ${DUMP}"
  log "  compare    : public 全テーブル（spatial_ref_sys を除く）の count(*) と alembic_version"
  exit 0
fi

# --- 後始末: 成功時のみ削除。失敗時は調査用に残す。 ----------------------
cleanup() {
  local rc=$?
  if [[ "${KEEP}" -eq 1 ]]; then
    log "INFO: --keep のため ${SCRATCH_DB} を保持します"
    return 0
  fi
  if [[ "${rc}" -ne 0 ]]; then
    log "INFO: 失敗調査のため ${SCRATCH_DB} を残します（不要なら dropdb -h ${SOCKET_DIR} ${SCRATCH_DB}）"
    return 0
  fi
  "${DROPDB}" -h "${SOCKET_DIR}" --if-exists "${SCRATCH_DB}" >/dev/null 2>&1 || true
  log "INFO: スクラッチDB ${SCRATCH_DB} を削除しました"
}
trap cleanup EXIT

# --- 復元 -----------------------------------------------------------------
log "1/3 スクラッチDBを再作成: ${SCRATCH_DB}"
"${DROPDB}" -h "${SOCKET_DIR}" --if-exists "${SCRATCH_DB}" >/dev/null 2>&1 || true
if ! "${CREATEDB}" -h "${SOCKET_DIR}" "${SCRATCH_DB}"; then
  err "createdb に失敗しました: ${SCRATCH_DB}"
  exit 1
fi

log "2/3 復元: ${DUMP} -> ${SCRATCH_DB}"
if ! "${PG_RESTORE}" --no-owner --no-privileges --exit-on-error \
    --host "${SOCKET_DIR}" --dbname "${SCRATCH_DB}" "${DUMP}"; then
  err "pg_restore に失敗しました（スクラッチDBは調査用に残します）"
  exit 1
fi

# --- 件数照合 -------------------------------------------------------------
log "3/3 テーブル件数を照合"
TABLE_LIST="$("${PSQL}" -h "${SOCKET_DIR}" -d "${SOURCE_DB}" -v ON_ERROR_STOP=1 -tAc \
  "select tablename from pg_tables where schemaname = 'public' and tablename <> 'spatial_ref_sys' order by 1")"
if [[ -z "${TABLE_LIST}" ]]; then
  err "比較対象テーブルが取得できません（source db: ${SOURCE_DB}）"
  exit 1
fi

CHECKED=0
MISMATCH=0
while IFS= read -r table; do
  [[ -z "${table}" ]] && continue
  src_count="$("${PSQL}" -h "${SOCKET_DIR}" -d "${SOURCE_DB}" -v ON_ERROR_STOP=1 -tAc \
    "select count(*) from \"${table}\"")"
  dst_count="$("${PSQL}" -h "${SOCKET_DIR}" -d "${SCRATCH_DB}" -v ON_ERROR_STOP=1 -tAc \
    "select count(*) from \"${table}\"")"
  CHECKED=$((CHECKED + 1))
  if [[ "${src_count}" != "${dst_count}" ]]; then
    MISMATCH=$((MISMATCH + 1))
    printf 'MISMATCH %-28s source=%s restored=%s\n' "${table}" "${src_count}" "${dst_count}"
  else
    printf '  ok %-28s %s\n' "${table}" "${src_count}"
  fi
done <<< "${TABLE_LIST}"

SRC_VER="$("${PSQL}" -h "${SOCKET_DIR}" -d "${SOURCE_DB}" -tAc \
  "select version_num from alembic_version order by version_num desc limit 1")"
DST_VER="$("${PSQL}" -h "${SOCKET_DIR}" -d "${SCRATCH_DB}" -tAc \
  "select version_num from alembic_version order by version_num desc limit 1")"
if [[ "${SRC_VER}" != "${DST_VER}" ]]; then
  MISMATCH=$((MISMATCH + 1))
  printf 'MISMATCH %-28s source=%s restored=%s\n' "alembic_version" "${SRC_VER}" "${DST_VER}"
else
  printf '  ok %-28s %s\n' "alembic_version" "${SRC_VER}"
fi

if [[ "${MISMATCH}" -ne 0 ]]; then
  err "件数不一致 ${MISMATCH} 件（検査 ${CHECKED} テーブル + alembic_version）"
  exit 1
fi

log "OK: 復元訓練 成功 — dump=${DUMP}"
log "  scratch_db=${SCRATCH_DB} tables=${CHECKED} alembic=${SRC_VER} (all counts matched)"
