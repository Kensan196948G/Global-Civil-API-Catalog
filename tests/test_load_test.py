"""scripts/load_test.py の単体テスト（外部ネットワーク不要）。

固定する振る舞い:

* パーセンタイルは線形補間で計算する（p50/p95/p99）。
* 安全弁: `--allow-production` 無しで非ループバックURL・10同時超を拒否する。
  `--allow-production` 時も `--base-url` 明示・5同時・10秒以内のみ許可する。
* 実HTTP（ローカルモック）で結果スキーマ・エラー率・ステータス分布を返す。
* SLO 判定は p95 ≤ 300ms / エラー率 < 1% の境界で正しく切り替わる。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import scripts.load_test as load_test


# --------------------------------------------------------------------------- #
# パーセンタイル
# --------------------------------------------------------------------------- #
def test_percentile_linear_interpolation() -> None:
    values = [1.0, 2.0, 3.0, 4.0, 5.0]

    assert load_test.percentile(values, 50) == 3.0
    assert load_test.percentile(values, 0) == 1.0
    assert load_test.percentile(values, 100) == 5.0
    assert load_test.percentile(values, 95) == pytest.approx(4.8)


def test_percentile_handles_empty_and_single_values() -> None:
    assert load_test.percentile([], 95) == 0.0
    assert load_test.percentile([7.5], 95) == 7.5


def test_latency_stats_reports_expected_keys() -> None:
    stats = load_test._latency_stats([10.0, 20.0, 30.0, 40.0])

    assert stats["p50"] == 25.0
    assert stats["p95"] == pytest.approx(38.5)
    assert stats["p99"] == pytest.approx(39.7)
    assert stats["min"] == 10.0
    assert stats["max"] == 40.0


# --------------------------------------------------------------------------- #
# 安全弁
# --------------------------------------------------------------------------- #
def _validate(base_url: str, **overrides) -> list[str]:
    kwargs = {
        "concurrency": 10,
        "duration": 30.0,
        "allow_production": False,
        "base_url_explicit": True,
    }
    kwargs.update(overrides)
    return load_test.validate_target(base_url, **kwargs)


def test_loopback_demo_target_with_ten_concurrency_is_allowed() -> None:
    assert _validate("http://127.0.0.1:49331") == []
    assert _validate("http://localhost:49331") == []


def test_non_loopback_requires_allow_production() -> None:
    errors = _validate("https://api.mirai-dx-platform.com")

    assert any("--allow-production" in error for error in errors)


def test_lan_target_is_not_treated_as_loopback() -> None:
    errors = _validate("http://192.168.0.185:49231")

    assert any("非ループバック" in error for error in errors)


def test_concurrency_above_ten_is_rejected_without_allow_production() -> None:
    errors = _validate("http://127.0.0.1:49331", concurrency=11)

    assert any("同時数は 10 まで" in error for error in errors)


def test_production_requires_explicit_base_url() -> None:
    errors = _validate(
        "http://127.0.0.1:49331",
        allow_production=True,
        base_url_explicit=False,
    )

    assert any("--base-url の明示" in error for error in errors)


def test_production_smoke_rejects_more_than_five_concurrency() -> None:
    errors = _validate(
        "https://api.example.com",
        allow_production=True,
        concurrency=6,
    )

    assert any("同時数は 5 まで" in error for error in errors)


def test_production_smoke_rejects_duration_above_ten_seconds() -> None:
    errors = _validate(
        "https://api.example.com",
        allow_production=True,
        duration=10.5,
    )

    assert any("10 秒まで" in error for error in errors)


def test_production_smoke_allows_five_concurrency_ten_seconds() -> None:
    assert _validate(
        "https://api.example.com",
        allow_production=True,
        concurrency=5,
        duration=10.0,
    ) == []


def test_invalid_url_and_invalid_numbers_are_rejected() -> None:
    assert _validate("ftp://127.0.0.1/x")
    assert _validate("http://127.0.0.1:49331", concurrency=0)
    assert _validate("http://127.0.0.1:49331", duration=0)


# --------------------------------------------------------------------------- #
# 集計
# --------------------------------------------------------------------------- #
def test_summarize_counts_errors_and_status_distribution() -> None:
    samples = [
        load_test.Sample(path="/a", latency_ms=10.0, status=200),
        load_test.Sample(path="/a", latency_ms=20.0, status=500),
        load_test.Sample(path="/a", latency_ms=5.0, error="ConnectionRefused"),
    ]

    summary = load_test._summarize(samples, duration=1.0)

    assert summary["requests"] == {
        "total": 3,
        "success": 1,
        "errors": 2,
        "error_rate": pytest.approx(2 / 3, abs=1e-6),
    }
    assert summary["status_distribution"] == {"200": 1, "500": 1, "error": 1}
    assert summary["rps"] == 3.0
    # レイテンシ統計は成功リクエストのみを対象にする。
    assert summary["latency_ms"]["p50"] == 10.0


# --------------------------------------------------------------------------- #
# ローカルHTTPモックに対する実測
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    status = 200

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib
        payload = b'{"ok": true}'
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture()
def mock_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_run_load_returns_result_schema(mock_server: str) -> None:
    result = load_test.run_load(
        mock_server,
        ["/api/health", "/api/catalog"],
        concurrency=2,
        duration=0.3,
        warmup=0.0,
    )

    assert result["target"]["base_url"] == mock_server
    assert result["target"]["concurrency"] == 2
    assert result["requests"]["total"] > 0
    assert result["requests"]["errors"] == 0
    assert result["requests"]["error_rate"] == 0.0
    assert result["status_distribution"] == {"200": result["requests"]["total"]}
    assert set(result["latency_ms"]) == {"p50", "p95", "p99", "mean", "min", "max"}
    assert set(result["by_path"]) == {"/api/health", "/api/catalog"}
    assert result["rps"] > 0


def test_run_load_counts_http_500_as_error(mock_server: str) -> None:
    _Handler.status = 500
    try:
        result = load_test.run_load(
            mock_server,
            ["/api/health"],
            concurrency=1,
            duration=0.2,
            warmup=0.0,
        )
    finally:
        _Handler.status = 200

    assert result["requests"]["errors"] == result["requests"]["total"]
    assert result["requests"]["error_rate"] == 1.0
    assert result["status_distribution"] == {"500": result["requests"]["total"]}


# --------------------------------------------------------------------------- #
# SLO 判定と Markdown
# --------------------------------------------------------------------------- #
def _result(p95: float, error_rate: float) -> dict:
    return {
        "latency_ms": {"p50": 1.0, "p95": p95, "p99": p95, "mean": 1.0, "min": 1.0, "max": 1.0},
        "requests": {"total": 100, "success": 100, "errors": 0, "error_rate": error_rate},
    }


def test_slo_evaluation_boundaries() -> None:
    assert load_test.evaluate_slo(_result(300.0, 0.0))["passed"] is True
    assert load_test.evaluate_slo(_result(300.01, 0.0))["passed"] is False
    assert load_test.evaluate_slo(_result(10.0, 0.0099))["passed"] is True
    assert load_test.evaluate_slo(_result(10.0, 0.01))["passed"] is False


def test_build_markdown_contains_measurements_and_slo() -> None:
    result = load_test.run_load(
        "http://127.0.0.1:1",  # 到達しないが build_markdown は結果 dict だけを見る
        ["/api/health"],
        concurrency=1,
        duration=0.05,
        warmup=0.0,
        timeout=0.2,
    )
    result["slo"] = load_test.evaluate_slo(result)

    markdown = load_test.build_markdown(result, result["slo"])

    assert "# 負荷試験結果" in markdown
    assert "p95" in markdown
    assert "SLO 判定" in markdown
    assert "総合判定" in markdown


# --------------------------------------------------------------------------- #
# CLI 安全弁
# --------------------------------------------------------------------------- #
def test_cli_rejects_non_loopback_without_allow_production(capsys) -> None:
    exit_code = load_test.main(
        ["--base-url", "https://api.example.com", "--concurrency", "1", "--duration", "1"]
    )

    assert exit_code == 2
    assert "allow-production" in capsys.readouterr().err


def test_cli_rejects_production_without_explicit_base_url(capsys) -> None:
    exit_code = load_test.main(["--allow-production", "--concurrency", "1", "--duration", "1"])

    assert exit_code == 2
    assert "--base-url の明示" in capsys.readouterr().err


def test_cli_writes_json_and_markdown(mock_server: str, tmp_path) -> None:
    json_path = tmp_path / "out.json"
    md_path = tmp_path / "out.md"

    exit_code = load_test.main(
        [
            "--base-url",
            mock_server,
            "--paths",
            "/api/health",
            "--concurrency",
            "2",
            "--duration",
            "0.3",
            "--warmup",
            "0",
            "--json-out",
            str(json_path),
            "--md-out",
            str(md_path),
        ]
    )

    assert exit_code == 0
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["requests"]["total"] > 0
    assert payload["slo"]["passed"] is True
    assert "総合判定: PASS" in md_path.read_text(encoding="utf-8")


def test_cli_exits_nonzero_when_slo_fails(mock_server: str) -> None:
    exit_code = load_test.main(
        [
            "--base-url",
            mock_server,
            "--paths",
            "/api/health",
            "--concurrency",
            "1",
            "--duration",
            "0.2",
            "--warmup",
            "0",
            "--slo-p95-ms",
            "0",
        ]
    )

    assert exit_code == 1
