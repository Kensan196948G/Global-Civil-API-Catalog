"""Static checks for scripts/deploy_release.sh.

The release script is the one place that restarts production, so at minimum its
syntax, help text and safety defaults must be verified on every PR. Behaviour
against a real systemd host is exercised by the operator runbook, not here.

The release-metadata tests below drive the real script end-to-end in a throwaway
``$HOME`` with stub ``git`` / ``systemctl`` / ``python3`` / ``curl`` binaries, so
no repository, database or service is touched.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_release.sh"

PREV_SHA = "1" * 40
TARGET_SHA = "2" * 40

GIT_STUB = """#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  "rev-parse --abbrev-ref HEAD") echo main ;;
  "status --porcelain --untracked-files=no") exit 0 ;;
  "rev-parse HEAD") echo "${STUB_PREV_SHA}" ;;
  "fetch --tags origin") exit 0 ;;
  rev-parse\\ --verify*) echo "${STUB_TARGET_SHA}" ;;
  merge\\ --ff-only*) exit 0 ;;
  reset\\ --hard*) exit 0 ;;
  checkout\\ --detach*) exit 0 ;;
  *) echo "git stub: unhandled: $*" >&2; exit 1 ;;
esac
"""

PYTHON_STUB = """#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  "-m alembic current") echo "20260906_08" ;;
  "-m alembic heads") echo "20261207_09 (head)" ;;
  "-m alembic upgrade head") exit 0 ;;
  "scripts/health_check.py") exit "${STUB_HEALTH_EXIT:-0}" ;;
  *) echo "python3 stub: unhandled: $*" >&2; exit 1 ;;
esac
"""

SYSTEMCTL_STUB = """#!/usr/bin/env bash
exit 0
"""

CURL_STUB = """#!/usr/bin/env bash
echo 200
"""


def _stub(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _deploy_env(tmp_path: Path, *, health_exit: int = 0) -> tuple[dict[str, str], Path, Path]:
    """Temporary HOME + stub PATH; returns (env, release_conf, local_db_conf)."""
    config = tmp_path / "home" / ".config" / "global-civil-api-catalog"
    config.mkdir(parents=True)
    local_db = config / "local-db.conf"
    local_db.write_text(
        "CATALOG_DATABASE_URL=postgresql+psycopg:///unit_test_placeholder\n",
        encoding="utf-8",
    )
    release_conf = config / "release.conf"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "git", GIT_STUB)
    _stub(bin_dir / "python3", PYTHON_STUB)
    _stub(bin_dir / "systemctl", SYSTEMCTL_STUB)
    _stub(bin_dir / "curl", CURL_STUB)

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
            "STUB_PREV_SHA": PREV_SHA,
            "STUB_TARGET_SHA": TARGET_SHA,
            "STUB_HEALTH_EXIT": str(health_exit),
        }
    )
    for key in ("CATALOG_ENV_CONF", "CATALOG_RELEASE_CONF", "CATALOG_PUBLIC_URL"):
        env.pop(key, None)
    return env, release_conf, local_db


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def test_successful_deploy_writes_release_conf(tmp_path: Path) -> None:
    """CATALOG_COMMIT is published before the restart; local-db.conf untouched."""
    env, release_conf, local_db = _deploy_env(tmp_path)
    local_db_before = local_db.read_text(encoding="utf-8")

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert release_conf.is_file(), result.stdout + result.stderr
    assert release_conf.read_text(encoding="utf-8") == f"CATALOG_COMMIT={TARGET_SHA}\n"
    assert stat.S_IMODE(release_conf.stat().st_mode) == 0o600
    # The DB-URL file is read (sourced) by the deploy but never rewritten.
    assert local_db.read_text(encoding="utf-8") == local_db_before


def test_dry_run_does_not_write_release_conf(tmp_path: Path) -> None:
    env, release_conf, local_db = _deploy_env(tmp_path)
    local_db_before = local_db.read_text(encoding="utf-8")

    result = _run(env, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert not release_conf.exists(), "dry-run must not write release metadata"
    assert local_db.read_text(encoding="utf-8") == local_db_before
    assert "would write CATALOG_COMMIT" in result.stdout


def test_failed_health_rolls_release_conf_back_to_prev(tmp_path: Path) -> None:
    """A rolled-back release must not keep advertising the failed target sha."""
    env, release_conf, _ = _deploy_env(tmp_path, health_exit=1)

    result = _run(env, "--timeout", "1")

    assert result.returncode != 0, result.stdout + result.stderr
    assert release_conf.read_text(encoding="utf-8") == f"CATALOG_COMMIT={PREV_SHA}\n"
    assert "rolling back" in result.stdout



def test_script_exists_and_is_executable() -> None:
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK), "deploy_release.sh must be executable"


def test_script_has_valid_bash_syntax() -> None:
    result = subprocess.run(
        ["bash", "-n", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_help_documents_cli_flags() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    for flag in ("--dry-run", "--no-migrate", "--ref", "--timeout", "--no-rollback"):
        assert flag in result.stdout, f"{flag} missing from --help output"


def test_rejects_unknown_arguments() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "--definitely-not-a-flag"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "unknown argument" in result.stderr


def test_no_hardcoded_credentials() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    lowered = text.lower()
    for marker in ("password=", "postgres://", "postgresql://", "neondb_owner", "api_key"):
        assert marker not in lowered, f"release script must not embed {marker!r}"


def test_takes_a_fresh_backup_after_migrations() -> None:
    """A pre-migration dump no longer matches the schema (drill, 2026-12-08)."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert "post-migration backup" in text
    assert "db_backup.py" in text
    # The backup is best-effort: a failure must not roll back a healthy code
    # release. It is logged as a warning instead of calling fail().
    assert "WARNING: post-migration backup failed" in text
