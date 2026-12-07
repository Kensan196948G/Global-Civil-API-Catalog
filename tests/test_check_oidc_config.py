"""Unit tests for scripts/check_oidc_config.py (no network, no secrets)."""

from __future__ import annotations

import json

from scripts.check_oidc_config import main

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SECRET = "not-a-real-secret-value"


def _env(**overrides: str) -> dict[str, str]:
    base = {
        "CATALOG_AUTH_MODE": "",
        "ENTRA_TENANT_ID": "",
        "ENTRA_CLIENT_ID": "",
        "ENTRA_CLIENT_SECRET": "",
        "CATALOG_BASE_URL": "https://catalog.example.test",
    }
    base.update(overrides)
    return base


def test_complete_oidc_config_passes() -> None:
    code = main([], env=_env(
        ENTRA_TENANT_ID=TENANT,
        ENTRA_CLIENT_ID=CLIENT,
        ENTRA_CLIENT_SECRET=SECRET,
    ))
    assert code == 0


def test_local_mode_requires_explicit_allowance() -> None:
    assert main([], env=_env(CATALOG_AUTH_MODE="local")) == 2
    assert main(["--allow-local"], env=_env(CATALOG_AUTH_MODE="local")) == 0


def test_partial_oidc_config_fails() -> None:
    # Tenant present => oidc mode, but client/secret missing.
    assert main([], env=_env(ENTRA_TENANT_ID=TENANT)) == 1


def test_invalid_guid_fails() -> None:
    code = main([], env=_env(
        ENTRA_TENANT_ID="not-a-guid",
        ENTRA_CLIENT_ID=CLIENT,
        ENTRA_CLIENT_SECRET=SECRET,
    ))
    assert code == 1


def test_http_base_url_outside_localhost_fails() -> None:
    code = main([], env=_env(
        CATALOG_AUTH_MODE="oidc",
        ENTRA_TENANT_ID=TENANT,
        ENTRA_CLIENT_ID=CLIENT,
        ENTRA_CLIENT_SECRET=SECRET,
        CATALOG_BASE_URL="http://catalog.example.test",
    ))
    assert code == 1


def test_http_localhost_is_allowed_for_development() -> None:
    code = main([], env=_env(
        CATALOG_AUTH_MODE="oidc",
        ENTRA_TENANT_ID=TENANT,
        ENTRA_CLIENT_ID=CLIENT,
        ENTRA_CLIENT_SECRET=SECRET,
        CATALOG_BASE_URL="http://localhost:49232",
    ))
    assert code == 0


def test_secret_value_is_never_printed(capsys) -> None:
    code = main([], env=_env(
        ENTRA_TENANT_ID=TENANT,
        ENTRA_CLIENT_ID=CLIENT,
        ENTRA_CLIENT_SECRET=SECRET,
    ))
    captured = capsys.readouterr()
    assert code == 0
    assert SECRET not in captured.out
    assert SECRET not in captured.err


def test_json_report_shape(capsys) -> None:
    code = main(["--json"], env=_env(CATALOG_AUTH_MODE="local"))
    assert code == 2
    report = json.loads(capsys.readouterr().out)
    assert report["exit_code"] == 2
    assert report["mode"] == "local"
    assert any(item["name"] == "mode" for item in report["checks"])


def test_invalid_explicit_mode_fails() -> None:
    code = main([], env=_env(CATALOG_AUTH_MODE="bogus"))
    assert code == 1
