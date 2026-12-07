"""Static checks for scripts/deploy_release.sh.

The release script is the one place that restarts production, so at minimum its
syntax, help text and safety defaults must be verified on every PR. Behaviour
against a real systemd host is exercised by the operator runbook, not here.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_release.sh"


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
