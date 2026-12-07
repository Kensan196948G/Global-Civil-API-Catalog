"""Scan tracked repository files for high-confidence credential patterns.

This is the CI tripwire for commits, not a history scanner: it reads the files
that ``git ls-files`` reports (falling back to a directory walk when git is not
available) and exits non-zero when anything matches:

    python3 scripts/scan_secrets.py            # whole tracked tree
    python3 scripts/scan_secrets.py web/ db/   # optional path prefixes

Rules are intentionally narrow (fixed token shapes rather than entropy
heuristics) so the gate stays at zero false positives on this repository.
Detected values are masked before printing: a secret scanner must never copy a
live credential into a build log. Add ``secret-scan: allow`` to a line to
allowlist a deliberate fixture.

This does not replace full-history scanning (gitleaks) or secret rotation; it
only stops new plaintext credentials from being committed to tracked files.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

MAX_FILE_BYTES = 2_000_000
ALLOWLIST_MARKER = "secret-scan: allow"
SKIP_DIRECTORIES = {".git", ".venv", "__pycache__", "node_modules"}

# Paths where placeholder database URLs are expected: CI service containers,
# test fixtures, documentation examples and .env examples. The other rules
# still apply everywhere, including these paths.
_DB_URL_EXCLUDE = re.compile(
    r"^(?:\.github/workflows/|tests/|docs/|samples/)|\.env\.example$"
)


@dataclass(frozen=True)
class Rule:
    """One credential pattern and the paths it applies to."""

    rule_id: str
    description: str
    pattern: re.Pattern[str]
    exclude: re.Pattern[str] | None = None

    def applies_to(self, path: str) -> bool:
        return self.exclude is None or self.exclude.search(path) is None


@dataclass(frozen=True)
class Finding:
    """A single masked match, safe to print in a public CI log."""

    path: str
    line_number: int
    rule_id: str
    masked: str

    def format(self) -> str:
        return f"{self.path}:{self.line_number}: {self.rule_id} ({self.masked})"


RULES: tuple[Rule, ...] = (
    Rule(
        "aws-access-key-id",
        "AWS access key ID",
        re.compile(
            r"(?<![A-Z0-9])(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|ABIA)"
            r"[A-Z0-9]{16}(?![A-Z0-9])"
        ),
    ),
    Rule(
        "google-api-key",
        "Google API key",
        re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    ),
    Rule(
        "github-token",
        "GitHub token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"),
    ),
    Rule(
        "slack-token",
        "Slack token",
        re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}"),
    ),
    Rule(
        "private-key",
        "Private key block",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----"),
    ),
    Rule(
        "db-url-password",
        "database URL with an inline password",
        re.compile(
            r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqp|"
            r"mssql(?:\+pyodbc)?)://[^\s:@/\"']+:[^\s@/\"']{3,}@[^\s/\"']+"
        ),
        exclude=_DB_URL_EXCLUDE,
    ),
)


def _mask(value: str) -> str:
    """Mask a match so CI logs never contain the usable credential."""
    keep = 4 if len(value) > 8 else 0
    return f"{value[:keep]}…(len={len(value)})"


def scan_text(text: str, path: str) -> list[Finding]:
    """Return every rule match in ``text``, attributed to ``path``.

    ``path`` also drives per-rule exclusions (see ``Rule.exclude``).
    """
    findings: list[Finding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if ALLOWLIST_MARKER in line:
            continue
        for rule in RULES:
            if not rule.applies_to(path):
                continue
            match = rule.pattern.search(line)
            if match is not None:
                findings.append(
                    Finding(
                        path=path,
                        line_number=line_number,
                        rule_id=rule.rule_id,
                        masked=_mask(match.group(0)),
                    )
                )
    return findings


def _git_tracked_files(root: Path) -> list[str] | None:
    """Tracked paths from ``git ls-files``; None when git cannot be used."""
    try:
        completed = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=root,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    entries = completed.stdout.decode("utf-8", "replace").split("\0")
    return [entry for entry in entries if entry]


def _walk_files(root: Path) -> Iterator[str]:
    for candidate in sorted(root.rglob("*")):
        relative = candidate.relative_to(root)
        if any(part in SKIP_DIRECTORIES for part in relative.parts):
            continue
        if candidate.is_file():
            yield relative.as_posix()


def iter_files(root: Path) -> Iterator[tuple[str, Path]]:
    """Yield ``(repository-relative path, absolute path)`` for candidates."""
    tracked = _git_tracked_files(root)
    names = tracked if tracked is not None else list(_walk_files(root))
    for name in names:
        path = root / name
        if path.is_file():
            yield name, path


def _is_selected(name: str, prefixes: Sequence[str]) -> bool:
    if not prefixes:
        return True
    for prefix in prefixes:
        normalized = prefix.strip().strip("/")
        if not normalized:
            return True
        if name == normalized or name.startswith(normalized + "/"):
            return True
    return False


def scan(root: Path, prefixes: Sequence[str] | None = None) -> tuple[list[Finding], int]:
    """Scan ``root``; returns ``(findings, files_scanned)``."""
    findings: list[Finding] = []
    scanned = 0
    selected = list(prefixes or [])
    for name, path in iter_files(root):
        if not _is_selected(name, selected):
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if len(raw) > MAX_FILE_BYTES or b"\0" in raw[:1024]:
            continue
        scanned += 1
        findings.extend(scan_text(raw.decode("utf-8", "replace"), name))
    return findings, scanned


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan tracked files for high-confidence credential patterns."
    )
    parser.add_argument("paths", nargs="*", help="optional tracked path prefixes")
    parser.add_argument("--root", default=".", help="repository root (default: cwd)")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    findings, scanned = scan(root, args.paths)
    for finding in findings:
        print(finding.format())
    print(
        f"secret scan: {len(findings)} finding(s) in {scanned} file(s)",
        file=sys.stderr,
    )
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
