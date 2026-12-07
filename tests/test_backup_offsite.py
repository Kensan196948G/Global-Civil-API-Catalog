"""scripts/backup_offsite.sh / scripts/restore_drill.sh の単体テスト。

外部ネットワーク・実 DB・実 Postgres には触れない。rsync/rclone/pg_restore は
PATH 上のスタブに差し替え、固定したい振る舞いだけを検証する:

* ``local:`` は rsync、``rclone:`` は rclone で転送先を選ぶ。
* 転送後に **転送先から** sha256 を取り直して照合する（自己申告の成功を信じない）。
* 転送先の dump を pg_restore --list に通す。
* ``--dry-run`` は何も転送せず、リモートにも触らない。
* 転送先未設定・scheme 不正は exit 2、転送/検証失敗は exit 1。
* 復元訓練は本番DB名や命名規約外のスクラッチDBを拒否する。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OFFSITE = ROOT / "scripts" / "backup_offsite.sh"
DRILL = ROOT / "scripts" / "restore_drill.sh"

DUMP_NAME = "gcac-20261207-142505.dump"
FAKE_ARCHIVE = b"PGDMP-fake-archive-for-tests"


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #
def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture()
def backup_dir(tmp_path: Path) -> Path:
    root = tmp_path / "backups"
    root.mkdir()
    dump = root / DUMP_NAME
    dump.write_bytes(FAKE_ARCHIVE)
    (root / f"{DUMP_NAME}.sha256").write_text(f"{_sha256(dump)}  {DUMP_NAME}\n", encoding="utf-8")
    return root


@pytest.fixture()
def stubs(tmp_path: Path) -> Path:
    """PATH 先頭に置くスタブ群。"""
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir()

    _exe(
        bin_dir / "pg_restore",
        """#!/usr/bin/env bash
if [[ "${1:-}" == "--list" ]]; then
  printf ';\\n'
  printf '123; 1259 16385 TABLE public catalog_entries kensan\\n'
  printf '456; 0 0 TABLE DATA public catalog_entries kensan\\n'
  printf '457; 0 0 TABLE DATA public audit_log kensan\\n'
  exit 0
fi
exit 0
""",
    )
    # restore_drill.sh は復元前に 4 ツールの存在を確認する。
    for name in ("psql", "createdb", "dropdb"):
        _exe(bin_dir / name, "#!/usr/bin/env bash\nexit 0\n")

    _exe(
        bin_dir / "rsync",
        """#!/usr/bin/env bash
set -euo pipefail
args=()
for a in "$@"; do
  [[ "$a" == "--" ]] && continue
  args+=("$a")
done
n=${#args[@]}
src="${args[$((n - 2))]}"
dst="${args[$((n - 1))]}"
if [[ -n "${RSYNC_LOG:-}" ]]; then
  echo "rsync $*" >> "${RSYNC_LOG}"
fi
mkdir -p "$dst"
cp -a "${src}." "$dst"/
""",
    )

    _exe(
        bin_dir / "rclone",
        """#!/usr/bin/env bash
set -euo pipefail
cmd="${1:-}"
shift || true
if [[ -n "${RCLONE_LOG:-}" ]]; then
  echo "rclone ${cmd} $*" >> "${RCLONE_LOG}"
fi
root="${RCLONE_ROOT:?RCLONE_ROOT required}"
case "$cmd" in
  copy)
    mkdir -p "${root}/remote"
    cp -a "${1}/." "${root}/remote/"
    ;;
  cat)
    f="${1##*/}"
    if [[ "${RCLONE_CORRUPT:-0}" == "1" ]]; then
      printf 'corrupted-bytes'
    else
      cat "${root}/remote/${f}"
    fi
    ;;
  copyto)
    f="${1##*/}"
    cp "${root}/remote/${f}" "${2}"
    ;;
  *)
    echo "unexpected rclone subcommand: ${cmd}" >&2
    exit 1
    ;;
esac
""",
    )
    return bin_dir


def _env(stubs: Path, tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("CATALOG_OFFSITE_TARGET", None)
    env["PATH"] = f"{stubs}{os.pathsep}{env.get('PATH', '')}"
    env["CATALOG_PG_BINDIR"] = str(stubs)
    env["CATALOG_OFFSITE_TARGET"] = f"local:{tmp_path / 'mirror'}"
    env.update(overrides)
    return env


def _run(script: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


# --------------------------------------------------------------------------- #
# 静的検査
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("script", [OFFSITE, DRILL])
def test_script_exists_and_is_executable(script: Path) -> None:
    assert script.is_file()
    assert os.access(script, os.X_OK), f"{script.name} must be executable"


@pytest.mark.parametrize("script", [OFFSITE, DRILL])
def test_script_has_valid_bash_syntax(script: Path) -> None:
    result = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_offsite_help_documents_flags() -> None:
    result = _run(OFFSITE, ["--help"], os.environ.copy())
    assert result.returncode == 0, result.stderr
    assert "--dry-run" in result.stdout


def test_drill_help_documents_flags() -> None:
    result = _run(DRILL, ["--help"], os.environ.copy())
    assert result.returncode == 0, result.stderr
    for flag in ("--dump", "--scratch-db", "--keep", "--dry-run"):
        assert flag in result.stdout


def test_offsite_rejects_unknown_argument() -> None:
    result = _run(OFFSITE, ["--definitely-not-a-flag"], os.environ.copy())
    assert result.returncode == 2
    assert "unknown argument" in result.stderr


def test_no_embedded_credentials() -> None:
    lowered = OFFSITE.read_text(encoding="utf-8").lower()
    for marker in ("password=", "postgres://", "postgresql://", "api_key"):
        assert marker not in lowered


# --------------------------------------------------------------------------- #
# 設定エラー（exit 2）
# --------------------------------------------------------------------------- #
def test_empty_target_is_config_error(stubs: Path, backup_dir: Path, tmp_path: Path) -> None:
    env = _env(stubs, tmp_path, CATALOG_OFFSITE_TARGET="", CATALOG_BACKUP_DIR=str(backup_dir))
    result = _run(OFFSITE, [], env)
    assert result.returncode == 2
    assert "CATALOG_OFFSITE_TARGET" in result.stderr


def test_invalid_scheme_is_config_error(stubs: Path, backup_dir: Path, tmp_path: Path) -> None:
    env = _env(
        stubs, tmp_path, CATALOG_OFFSITE_TARGET="s3:bucket", CATALOG_BACKUP_DIR=str(backup_dir)
    )
    result = _run(OFFSITE, [], env)
    assert result.returncode == 2
    assert "scheme" in result.stderr


def test_relative_local_path_is_config_error(
    stubs: Path, backup_dir: Path, tmp_path: Path
) -> None:
    env = _env(
        stubs,
        tmp_path,
        CATALOG_OFFSITE_TARGET="local:relative/path",
        CATALOG_BACKUP_DIR=str(backup_dir),
    )
    result = _run(OFFSITE, [], env)
    assert result.returncode == 2
    assert "絶対パス" in result.stderr


# --------------------------------------------------------------------------- #
# 転送失敗（exit 1）
# --------------------------------------------------------------------------- #
def test_missing_dump_is_failure(stubs: Path, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    env = _env(stubs, tmp_path, CATALOG_BACKUP_DIR=str(empty))
    result = _run(OFFSITE, [], env)
    assert result.returncode == 1
    assert "見つかりません" in result.stderr


def test_source_sidecar_mismatch_blocks_transfer(
    stubs: Path, backup_dir: Path, tmp_path: Path
) -> None:
    (backup_dir / f"{DUMP_NAME}.sha256").write_text(f"{'0' * 64}  {DUMP_NAME}\n", encoding="utf-8")
    env = _env(stubs, tmp_path, CATALOG_BACKUP_DIR=str(backup_dir))
    result = _run(OFFSITE, [], env)
    assert result.returncode == 1
    assert "sidecar" in result.stderr
    assert not (tmp_path / "mirror").exists(), "破損dumpを転送してはいけない"


def test_destination_checksum_mismatch_is_failure(
    stubs: Path, backup_dir: Path, tmp_path: Path
) -> None:
    env = _env(
        stubs,
        tmp_path,
        CATALOG_BACKUP_DIR=str(backup_dir),
        CATALOG_OFFSITE_TARGET="rclone:minio:rsp-audit/gcac",
        RCLONE_ROOT=str(tmp_path / "remote-root"),
        RCLONE_CORRUPT="1",
    )
    result = _run(OFFSITE, [], env)
    assert result.returncode == 1
    assert "sha256 不一致" in result.stderr


# --------------------------------------------------------------------------- #
# local: rsync 経路
# --------------------------------------------------------------------------- #
def test_local_transfer_verifies_checksum_and_archive(
    stubs: Path, backup_dir: Path, tmp_path: Path
) -> None:
    env = _env(stubs, tmp_path, CATALOG_BACKUP_DIR=str(backup_dir))
    result = _run(OFFSITE, [], env)

    assert result.returncode == 0, result.stderr
    mirrored = tmp_path / "mirror" / DUMP_NAME
    assert mirrored.read_bytes() == FAKE_ARCHIVE
    assert _sha256(mirrored) == _sha256(backup_dir / DUMP_NAME)
    assert "sha256 一致" in result.stdout
    assert "pg_restore --list" in result.stdout
    assert "table data entr(ies) readable" in result.stdout


def test_dry_run_transfers_nothing(stubs: Path, backup_dir: Path, tmp_path: Path) -> None:
    log = tmp_path / "rsync.log"
    env = _env(
        stubs,
        tmp_path,
        CATALOG_BACKUP_DIR=str(backup_dir),
        RSYNC_LOG=str(log),
    )
    result = _run(OFFSITE, ["--dry-run"], env)

    assert result.returncode == 0, result.stderr
    assert "DRY-RUN" in result.stdout
    assert not (tmp_path / "mirror").exists()
    assert not log.exists(), "dry-run で rsync を呼んではいけない"


# --------------------------------------------------------------------------- #
# rclone: 経路
# --------------------------------------------------------------------------- #
def test_rclone_transfer_uses_copy_and_reads_back(
    stubs: Path, backup_dir: Path, tmp_path: Path
) -> None:
    log = tmp_path / "rclone.log"
    env = _env(
        stubs,
        tmp_path,
        CATALOG_BACKUP_DIR=str(backup_dir),
        CATALOG_OFFSITE_TARGET="rclone:minio:rsp-audit/gcac",
        RCLONE_ROOT=str(tmp_path / "remote-root"),
        RCLONE_LOG=str(log),
    )
    result = _run(OFFSITE, [], env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "remote-root" / "remote" / DUMP_NAME).read_bytes() == FAKE_ARCHIVE
    invocations = log.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("rclone copy") for line in invocations)
    assert any(line.startswith("rclone cat") for line in invocations), (
        "転送先から読み戻す必要がある"
    )
    assert any(line.startswith("rclone copyto") for line in invocations)


# --------------------------------------------------------------------------- #
# restore_drill.sh の安全弁
# --------------------------------------------------------------------------- #
def test_drill_rejects_production_database_name(
    stubs: Path, backup_dir: Path, tmp_path: Path
) -> None:
    env = _env(stubs, tmp_path, CATALOG_BACKUP_DIR=str(backup_dir))
    result = _run(DRILL, ["--scratch-db", "global_civil_api_catalog"], env)
    assert result.returncode == 2
    assert "gcac_restore" in result.stderr


def test_drill_rejects_unprefixed_scratch_db(stubs: Path, backup_dir: Path, tmp_path: Path) -> None:
    env = _env(stubs, tmp_path, CATALOG_BACKUP_DIR=str(backup_dir))
    result = _run(DRILL, ["--scratch-db", "some_other_db"], env)
    assert result.returncode == 2


def test_drill_dry_run_creates_nothing(stubs: Path, backup_dir: Path, tmp_path: Path) -> None:
    log = tmp_path / "createdb.log"
    env = _env(stubs, tmp_path, CATALOG_BACKUP_DIR=str(backup_dir), DRILL_LOG=str(log))
    # createdb スタブは呼ばれたらログを残すよう差し替える
    _exe(
        stubs / "createdb",
        "#!/usr/bin/env bash\n"
        'if [[ -n "${DRILL_LOG:-}" ]]; then\n'
        '  echo "createdb $*" >> "${DRILL_LOG}"\n'
        "fi\n"
        "exit 0\n",
    )
    result = _run(DRILL, ["--dry-run"], env)

    assert result.returncode == 0, result.stderr
    assert "DRY-RUN" in result.stdout
    assert not log.exists(), "dry-run で createdb を呼んではいけない"


def test_drill_missing_dump_is_failure(stubs: Path, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    env = _env(stubs, tmp_path, CATALOG_BACKUP_DIR=str(empty))
    result = _run(DRILL, ["--dry-run"], env)
    assert result.returncode == 1
    assert "見つかりません" in result.stderr
