#!/usr/bin/env bash
# Production release helper for Global Civil API Catalog.
#
# The production host is this working tree: the systemd user units run
# web/server.py and web/api_v1.py straight out of it. A "deploy" is therefore
# fetch + fast-forward + schema check + restart + verified health, with the
# previous commit kept as the rollback point.
#
# Design goals (see reports/evaluation/2026-09-13-after-assessment.md H-4):
#   * migrations are applied as part of the release, not remembered by hand
#   * a release either ends healthy or is rolled back and reported
#   * no secret is ever printed; the DB URL only reaches alembic via env
#   * the deployed commit is published to /api/v1/health (CATALOG_COMMIT in
#     ~/.config/global-civil-api-catalog/release.conf, read by the unit)
#
# Usage:
#   scripts/deploy_release.sh                 # deploy origin/main
#   scripts/deploy_release.sh --dry-run       # show the plan, change nothing
#   scripts/deploy_release.sh --no-migrate    # refuse pending migrations
#   scripts/deploy_release.sh --no-rollback   # keep failed code for inspection
#   scripts/deploy_release.sh --ref <sha>     # deploy an explicit commit
#   scripts/deploy_release.sh --timeout <s>   # health probe budget (default 90)
#   scripts/deploy_release.sh --public-url <url>  # override the public probe
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

DRY_RUN=0
APPLY_MIGRATIONS=1
ROLLBACK_ON_FAILURE=1
TARGET_REF="origin/main"
HEALTH_TIMEOUT=90
PUBLIC_URL="${CATALOG_PUBLIC_URL:-https://api.mirai-dx-platform.com/}"

usage() {
  sed -n '/^# Usage:/,/^set -euo pipefail/p' "${BASH_SOURCE[0]}" \
    | sed '/^set -euo pipefail/d; s/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --no-migrate) APPLY_MIGRATIONS=0 ;;
    --no-rollback) ROLLBACK_ON_FAILURE=0 ;;
    --ref) TARGET_REF="${2:?--ref requires a value}"; shift ;;
    --timeout) HEALTH_TIMEOUT="${2:?--timeout requires seconds}"; shift ;;
    --public-url) PUBLIC_URL="${2:?--public-url requires a URL}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

log() { printf '[deploy] %s\n' "$*"; }
fail() { printf '[deploy][ERROR] %s\n' "$*" >&2; exit 1; }
run() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '[deploy][dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

# Publish the deployed commit for /api/v1/health (CATALOG_COMMIT). Written
# BEFORE the restart so the unit's EnvironmentFile picks it up, and atomically
# (tmp + rename, 0600) so a half-written file is never read. local-db.conf is
# untouched: this is a separate file on purpose.
write_release_conf() {
  local sha="$1"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log "dry-run: would write CATALOG_COMMIT=${sha} to ${RELEASE_CONF}"
    return 0
  fi
  (
    umask 077
    mkdir -p "$(dirname "${RELEASE_CONF}")"
    printf 'CATALOG_COMMIT=%s\n' "${sha}" > "${RELEASE_CONF}.tmp.$$"
    mv "${RELEASE_CONF}.tmp.$$" "${RELEASE_CONF}"
  )
  log "release metadata: CATALOG_COMMIT=${sha} -> ${RELEASE_CONF}"
}

STATE_DIR="${HOME}/.local/state/global-civil-api-catalog"
DEPLOY_LOG="${STATE_DIR}/deploys.log"
ENV_CONF="${CATALOG_ENV_CONF:-${HOME}/.config/global-civil-api-catalog/local-db.conf}"
# Deployed-commit metadata for /api/v1/health. Deliberately a SEPARATE file:
# local-db.conf carries the DB URL and must never be rewritten by a deploy.
RELEASE_CONF="${CATALOG_RELEASE_CONF:-${HOME}/.config/global-civil-api-catalog/release.conf}"
SYSTEMD_ENV=(XDG_RUNTIME_DIR="/run/user/$(id -u)" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus")

cd "${REPO_ROOT}"

[[ -d .git || -f .git ]] || fail "${REPO_ROOT} is not a git worktree"
[[ -f "${ENV_CONF}" ]] || fail "missing ${ENV_CONF} (CATALOG_DATABASE_URL source)"
command -v git >/dev/null || fail "git not found"
command -v systemctl >/dev/null || fail "systemctl not found"

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [[ "${TARGET_REF}" == "origin/main" && "${BRANCH}" != "main" ]]; then
  fail "refusing to deploy from branch '${BRANCH}' (checkout main first, or pass --ref)"
fi

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  git status --short --untracked-files=no >&2
  fail "tracked changes present; commit/stash them before deploying"
fi

PREV="$(git rev-parse HEAD)"
log "fetching origin"
run git fetch --tags origin
TARGET="$(git rev-parse --verify "${TARGET_REF}^{commit}")" || fail "cannot resolve ${TARGET_REF}"
log "current ${PREV:0:12} -> target ${TARGET:0:12} (${TARGET_REF})"

if [[ "${PREV}" == "${TARGET}" ]]; then
  log "already at target; restarting only to reconcile process state"
fi

if [[ "${DRY_RUN}" -eq 0 && "${PREV}" != "${TARGET}" ]]; then
  git merge --ff-only "${TARGET}" >/dev/null
fi

# --- schema gate -----------------------------------------------------------
# shellcheck source=/dev/null
set -a; . "${ENV_CONF}"; set +a
[[ -n "${CATALOG_DATABASE_URL:-}" ]] || fail "CATALOG_DATABASE_URL is not set by ${ENV_CONF}"

PYTHON="${HOME}/.local/share/global-civil-api-catalog/venv/bin/python"
[[ -x "${PYTHON}" ]] || PYTHON="$(command -v python3)"

alembic_value() {
  "${PYTHON}" -m alembic "$@" 2>/dev/null | sed -nE 's/^([0-9]{8}_[0-9]{2,})( \(head\))?$/\1/p' | head -1
}

CURRENT_REV="$(alembic_value current || true)"
HEAD_REV="$(alembic_value heads || true)"
if [[ -z "${HEAD_REV}" ]]; then
  fail "could not read alembic heads (is alembic installed for ${PYTHON}?)"
fi
if [[ "${CURRENT_REV}" != "${HEAD_REV}" ]]; then
  if [[ "${APPLY_MIGRATIONS}" -eq 0 ]]; then
    fail "schema is at '${CURRENT_REV:-none}' but head is '${HEAD_REV}' and --no-migrate was given"
  fi
  log "applying migrations: ${CURRENT_REV:-none} -> ${HEAD_REV}"
  run "${PYTHON}" -m alembic upgrade head
else
  log "schema already at head (${HEAD_REV})"
fi

# A dump taken before a migration no longer matches the schema, so the next
# restore drill would (correctly) fail against it — this actually happened on
# 2026-12-08 (see reports/quality/2026-12-08-restore-drill.md). Whenever the
# schema moved, leave behind a dump that matches it. A backup failure is
# logged loudly but does not fail an otherwise healthy release; the monthly
# drill and the alert path cover broken backups separately.
if [[ "${CURRENT_REV}" != "${HEAD_REV}" && "${DRY_RUN}" -eq 0 ]]; then
  log "taking post-migration backup"
  if ! python3 scripts/db_backup.py --keep 14; then
    log "WARNING: post-migration backup failed; run scripts/db_backup.py manually"
  fi
fi

# --- release metadata ------------------------------------------------------
# Before the restart, so the restarted unit serves the new commit in
# GET /api/v1/health. On a failed release rollback() rewrites PREV's sha.
write_release_conf "${TARGET}"

# --- restart + verified health --------------------------------------------
restart_services() {
  run systemctl --user restart global-civil-api-catalog-web.service
  run systemctl --user restart global-civil-api-catalog-api.service
}

probe_health() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT))
  while (( SECONDS < deadline )); do
    if python3 scripts/health_check.py >/dev/null 2>&1; then
      return 0
    fi
    sleep 3
  done
  return 1
}

rollback() {
  log "rolling back to ${PREV:0:12}"
  if [[ "${BRANCH}" == "main" ]]; then
    git reset --hard "${PREV}" >/dev/null
  else
    git checkout --detach "${PREV}" >/dev/null
  fi
  # The running code is PREV again, so health must report PREV, not TARGET.
  write_release_conf "${PREV}"
  restart_services || true
  log "code rolled back; if migrations were applied, downgrade them manually (alembic downgrade)"
}

log "restarting catalog services"
restart_services

if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "dry-run complete; nothing was restarted or written"
  exit 0
fi

if probe_health; then
  HEALTH="ok"
  log "health OK after deploy"
else
  HEALTH="failed"
  log "health probe did not pass within ${HEALTH_TIMEOUT}s"
  if [[ "${ROLLBACK_ON_FAILURE}" -eq 1 ]]; then
    rollback
    HEALTH="rolled_back"
  fi
fi

PUBLIC_CODE="$(curl -s -m 10 -o /dev/null -w '%{http_code}' "${PUBLIC_URL}" 2>/dev/null || true)"
case "${PUBLIC_CODE}" in
  200|301|302|401|403) PUBLIC_STATE="reachable(${PUBLIC_CODE})" ;;
  *) PUBLIC_STATE="unexpected(${PUBLIC_CODE:-no-response})" ;;
esac

mkdir -p "${STATE_DIR}"
printf '%s prev=%s target=%s health=%s public=%s\n' \
  "$(date -Iseconds)" "${PREV:0:12}" "${TARGET:0:12}" "${HEALTH}" "${PUBLIC_STATE}" >> "${DEPLOY_LOG}"
log "public endpoint ${PUBLIC_STATE}"

[[ "${HEALTH}" == "ok" ]] || fail "release did not complete healthily (health=${HEALTH})"
log "release complete"
