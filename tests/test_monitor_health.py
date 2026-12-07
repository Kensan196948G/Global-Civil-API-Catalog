"""scripts/monitor_health.py / scripts/check_monitor_heartbeat.py の単体テスト。

固定する振る舞い（「静かに壊れる」ものだけ）:

* 公開URLの 302 / 401 / 403 は Cloudflare Access の正常応答であり、異常扱い
  しない。かつ **リダイレクトを追従しない**（追従すると Access のログイン
  画面 200 を取りに行き、オリジン停止を見逃す）。
* ローカル health の 503（DB unavailable）は DEGRADED → exit 1。
* 通知先が落ちていても監視結果（exit code）は変わらない。
* ``--dry-run`` は Webhook を叩かず、状態ファイルも更新しない。
* 通知は **状態遷移時のみ**（INITIAL / INCIDENT / RECOVERY / CHANGE）。
  同一状態の連続実行では通知しない。
* heartbeat が古い場合 watchdog は通知して exit 1。Webhook 未設定なら
  exit 0 で journal 警告のみ。
"""

from __future__ import annotations

import io
import json
import threading
import urllib.error
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.check_monitor_heartbeat as monitor_heartbeat
import scripts.monitor_health as monitor_health

WEBHOOK = "https://hooks.example.invalid/services/T000/B000/XXXX"


@pytest.fixture(autouse=True)
def _isolated_monitor_state(tmp_path: Path, monkeypatch) -> None:
    """状態ファイルは必ずテスト専用パスへ。

    実ホームの状態ファイルを読み書きすると、テスト間で前回状態が共有されて
    抑制/復旧の分岐が実行順に依存する。monitor と watchdog の双方が同じ
    環境変数を見るので、ここで一元化する。
    """
    monkeypatch.setenv(monitor_health.STATE_FILE_ENV, str(tmp_path / "monitor-state.json"))


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b'{"ok":true}') -> None:
        self.status = status
        self._body = io.BytesIO(body)

    def read(self, amount: int | None = None) -> bytes:
        return self._body.read(amount if amount is not None else -1)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


def _capture_webhook(monkeypatch) -> list[dict]:
    """Webhook POST を捕まえる。URL は request.full_url、本文は JSON に戻す。"""
    sent: list[dict] = []

    def _urlopen(request, timeout=None, **kwargs):  # noqa: ANN001, ANN202 - urllib 互換
        sent.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "payload": json.loads(request.data.decode("utf-8")),
            }
        )
        return _FakeResponse()

    monkeypatch.setattr(monitor_health.urllib.request, "urlopen", _urlopen)
    return sent


def _install_probe(monkeypatch, *, local: monitor_health.Probe, public: monitor_health.Probe):
    calls: list[str] = []

    def _probe(url: str, timeout: float = monitor_health.DEFAULT_TIMEOUT) -> monitor_health.Probe:
        calls.append(url)
        return local if url.startswith("http://127.0.0.1") else public

    monkeypatch.setattr(monitor_health, "probe_http", _probe)
    return calls


HEALTHY_LOCAL = monitor_health.Probe(
    status=200, body='{"status":"ok","database":"ok"}', latency_ms=10.0
)
DEGRADED_LOCAL = monitor_health.Probe(
    status=503, body='{"status":"degraded","database":"unavailable"}', latency_ms=10.0
)
ACCESS_302 = monitor_health.Probe(status=302, body="", latency_ms=25.0)


def _json_document(capsys) -> dict:
    """--json の stdout だけを読む（stderr の警告行は含めない）。"""
    captured = capsys.readouterr()
    return json.loads(captured.out)


def _run_json(args: list[str], capsys) -> tuple[int, dict]:
    """main() を実行し (exit code, JSON document) を返す。"""
    code = monitor_health.main(args)
    return code, _json_document(capsys)


def _iso_ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _write_heartbeat(path: Path, *, seconds_ago: float, **fields) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema": 1,
        "last_run_at": _iso_ago(seconds_ago),
        "last_ok_at": _iso_ago(seconds_ago),
        "last_status": "OK",
        "consecutive": 1,
    }
    document.update(fields)
    path.write_text(json.dumps(document), encoding="utf-8")


# --------------------------------------------------------------------------- #
# 公開URL: Access の 302 を誤検知しない
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [200, 301, 302, 401, 403])
def test_public_reachable_statuses_are_ok(monkeypatch, status: int) -> None:
    _install_probe(
        monkeypatch,
        local=HEALTHY_LOCAL,
        public=monitor_health.Probe(status=status, body="", latency_ms=5.0),
    )
    assert monitor_health.main([]) == 0


def test_public_302_does_not_notify(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _install_probe(monkeypatch, local=HEALTHY_LOCAL, public=ACCESS_302)

    assert monitor_health.main(["--json"]) == 0
    document = _json_document(capsys)

    assert document["status"] == "OK"
    assert document["checks"][1]["http_status"] == 302
    assert document["checks"][1]["status"] == "OK"
    assert sent == []


def test_public_503_is_failure_and_notified(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _install_probe(
        monkeypatch,
        local=HEALTHY_LOCAL,
        public=monitor_health.Probe(status=503, body="<html>bad gateway</html>", latency_ms=8.0),
    )

    assert monitor_health.main(["--json"]) == 1
    document = _json_document(capsys)

    assert document["status"] == "FAIL"
    assert document["checks"][1]["status"] == "FAIL"
    assert document["alert"]["attempted"] is True
    assert document["alert"]["ok"] is True
    assert len(sent) == 1
    assert sent[0]["method"] == "POST"
    assert "FAIL" in sent[0]["payload"]["text"]


def test_public_transport_failure_is_failure(monkeypatch) -> None:
    _install_probe(
        monkeypatch,
        local=HEALTHY_LOCAL,
        public=monitor_health.Probe(
            status=None, latency_ms=1.0, error="URLError/ConnectionRefusedError: refused"
        ),
    )
    assert monitor_health.main([]) == 1


def test_public_timeout_is_failure(monkeypatch) -> None:
    _install_probe(
        monkeypatch,
        local=HEALTHY_LOCAL,
        public=monitor_health.Probe(
            status=None, latency_ms=10000.0, error="URLError/TimeoutError: timed out"
        ),
    )
    assert monitor_health.main([]) == 1


def test_public_unexpected_4xx_is_degraded(monkeypatch) -> None:
    _install_probe(
        monkeypatch,
        local=HEALTHY_LOCAL,
        public=monitor_health.Probe(status=404, body="not found", latency_ms=5.0),
    )
    assert monitor_health.main([]) == 1


# --------------------------------------------------------------------------- #
# ローカル health: DB 障害は DEGRADED（プロセスは生きている）
# --------------------------------------------------------------------------- #
def test_local_503_database_unavailable_is_degraded_and_notified(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    assert monitor_health.main(["--json"]) == 1
    document = _json_document(capsys)

    assert document["status"] == "DEGRADED"
    assert document["checks"][0]["status"] == "DEGRADED"
    assert "database=unavailable" in document["checks"][0]["detail"]
    text = sent[0]["payload"]["text"]
    assert "DEGRADED" in text
    assert "database=unavailable" in text


def test_local_200_without_database_field_is_degraded(monkeypatch) -> None:
    """web の /api/health（DB 非依存）を誤って監視先にした場合の取り違え検知。"""
    _install_probe(
        monkeypatch,
        local=monitor_health.Probe(status=200, body='{"status":"ok"}', latency_ms=5.0),
        public=ACCESS_302,
    )
    assert monitor_health.main([]) == 1


def test_local_transport_failure_is_fail(monkeypatch, capsys) -> None:
    _install_probe(
        monkeypatch,
        local=monitor_health.Probe(
            status=None, latency_ms=1.0, error="URLError/ConnectionRefusedError: x"
        ),
        public=ACCESS_302,
    )
    assert monitor_health.main(["--json"]) == 1
    document = _json_document(capsys)
    assert document["status"] == "FAIL"
    assert document["checks"][0]["status"] == "FAIL"


# --------------------------------------------------------------------------- #
# 通知: 失敗しても監視は落ちない / dry-run / 未設定
# --------------------------------------------------------------------------- #
def test_notification_failure_keeps_monitor_exit_code(monkeypatch, capsys) -> None:
    """Webhook が落ちていても exit 1（DEGRADED）で、例外を出さない。"""
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)

    def _boom(*args, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(monitor_health.urllib.request, "urlopen", _boom)
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    assert monitor_health.main(["--json"]) == 1
    document = _json_document(capsys)

    assert document["status"] == "DEGRADED"
    assert document["alert"]["attempted"] is True
    assert document["alert"]["ok"] is False
    assert "ConnectionRefusedError" in document["alert"]["error"]


def test_notification_http_error_is_recorded(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    monkeypatch.setattr(
        monitor_health.urllib.request,
        "urlopen",
        lambda *a, **k: _FakeResponse(status=500, body=b"boom"),
    )
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    assert monitor_health.main(["--json"]) == 1
    document = _json_document(capsys)
    assert document["alert"]["ok"] is False
    assert document["alert"]["http_status"] == 500


def test_webhook_unset_skips_notification(monkeypatch, capsys) -> None:
    monkeypatch.delenv(monitor_health.ALERT_ENV, raising=False)
    sent = _capture_webhook(monkeypatch)
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    assert monitor_health.main(["--json"]) == 1
    document = _json_document(capsys)
    assert document["alert"]["attempted"] is False
    assert monitor_health.ALERT_ENV in document["alert"]["reason"]
    assert sent == []


def test_dry_run_suppresses_notification(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    assert monitor_health.main(["--json", "--dry-run"]) == 1
    document = _json_document(capsys)
    assert document["alert"]["attempted"] is False
    assert document["alert"]["reason"] == "dry-run"
    assert sent == []


def test_human_output_reports_both_checks(monkeypatch, capsys) -> None:
    _install_probe(monkeypatch, local=HEALTHY_LOCAL, public=ACCESS_302)
    assert monitor_health.main([]) == 0
    out = capsys.readouterr().out
    assert "local_api" in out
    assert "public_edge" in out
    assert "MONITOR: OK" in out


def test_json_output_has_structured_checks(monkeypatch, capsys) -> None:
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)
    assert monitor_health.main(["--json"]) == 1
    document = _json_document(capsys)
    assert set(document) == {"status", "checked_at", "checks", "alert", "transition"}
    assert [c["name"] for c in document["checks"]] == ["local_api", "public_edge"]
    assert set(document["checks"][0]) == {
        "name",
        "url",
        "status",
        "http_status",
        "detail",
        "latency_ms",
    }


def test_both_checks_disabled_is_usage_error() -> None:
    with pytest.raises(SystemExit) as excinfo:
        monitor_health.main(["--no-local", "--no-public"])
    assert excinfo.value.code == 2


def test_invalid_url_is_usage_error(monkeypatch) -> None:
    def _should_not_be_called(*args, **kwargs):
        raise AssertionError("URL 検証前に probe してはいけない")

    monkeypatch.setattr(monitor_health, "probe_http", _should_not_be_called)
    with pytest.raises(SystemExit) as excinfo:
        monitor_health.main(["--local-url", "ftp://example.invalid"])
    assert excinfo.value.code == 2


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("http://127.0.0.1:49232", "http://127.0.0.1:49232/api/v1/health"),
        ("http://127.0.0.1:49232/", "http://127.0.0.1:49232/api/v1/health"),
        ("http://127.0.0.1:49232/api/v1/health", "http://127.0.0.1:49232/api/v1/health"),
    ],
)
def test_local_health_url_normalisation(base: str, expected: str) -> None:
    assert monitor_health._local_health_url(base) == expected


# --------------------------------------------------------------------------- #
# 実HTTP: リダイレクトを追従しないこと（monkeypatch では固定できない）
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    hits: list[str] = []

    def log_message(self, format, *args) -> None:  # noqa: A002 - stdlib
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib
        type(self).hits.append(self.path)
        if self.path == "/start":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if self.path == "/health-503":
            body = b'{"status":"degraded","database":"unavailable"}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def local_http_server():
    _Handler.hits = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_probe_does_not_follow_redirect(local_http_server: str) -> None:
    probe = monitor_health.probe_http(f"{local_http_server}/start", timeout=5)
    assert probe.status == 302
    # /login を取りに行っていたら追従している（Access のログイン画面を正常と誤認する）
    assert _Handler.hits == ["/start"]


def test_probe_surfaces_503_json_body(local_http_server: str) -> None:
    probe = monitor_health.probe_http(f"{local_http_server}/health-503", timeout=5)
    assert probe.status == 503
    assert json.loads(probe.body)["database"] == "unavailable"


def test_loopback_probe_bypasses_egress_proxy(monkeypatch, local_http_server: str) -> None:
    """HTTP_PROXY 環境でもローカル監視は直接叩く（502 への化けを防ぐ）。"""
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    probe = monitor_health.probe_http(f"{local_http_server}/health-ok", timeout=5)
    assert probe.status == 200


def test_probe_classifies_transport_failure(monkeypatch) -> None:
    """接続拒否・タイムアウトは例外にせず「応答なし（FAIL の材料）」に畳む。"""

    class _BoomOpener:
        def open(self, request, timeout=None):  # noqa: ANN001, ANN202 - urllib 互換
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(
        monitor_health.urllib.request, "build_opener", lambda *handlers: _BoomOpener()
    )
    probe = monitor_health.probe_http("http://127.0.0.1:9/", timeout=1)
    assert probe.status is None
    assert probe.error is not None
    assert "ConnectionRefusedError" in probe.error


# --------------------------------------------------------------------------- #
# OnFailure（unit 失敗）通知モード
# --------------------------------------------------------------------------- #
def test_notify_unit_failure_dry_run_prints_text(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    monkeypatch.setattr(
        monitor_health,
        "collect_unit_state",
        lambda unit, timeout=5.0: {
            "ActiveState": "failed",
            "Result": "exit-code",
            "ExecMainStatus": "1",
        },
    )

    code = monitor_health.main(
        ["--notify-unit-failure", "global-civil-api-catalog-db-backup", "--dry-run"]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert "global-civil-api-catalog-db-backup.service" in out
    assert "Result=exit-code" in out
    assert sent == []


def test_notify_unit_failure_posts_slack_compatible_payload(monkeypatch) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    monkeypatch.setattr(
        monitor_health,
        "collect_unit_state",
        lambda unit, timeout=5.0: {"ActiveState": "failed", "Result": "exit-code"},
    )

    assert monitor_health.main(["--notify-unit-failure", "gcac-db-backup"]) == 0
    assert len(sent) == 1
    assert sent[0]["url"] == WEBHOOK
    assert "gcac-db-backup.service" in sent[0]["payload"]["text"]


def test_notify_unit_failure_without_webhook_is_quiet_success(monkeypatch, capsys) -> None:
    """Webhook 未設定は「通知チャネルが無い」だけ。unit を failed にしない。"""
    monkeypatch.delenv(monitor_health.ALERT_ENV, raising=False)
    sent = _capture_webhook(monkeypatch)
    monkeypatch.setattr(monitor_health, "collect_unit_state", lambda unit, timeout=5.0: {})

    assert monitor_health.main(["--notify-unit-failure", "gcac-db-backup"]) == 0
    assert sent == []
    assert "送信なし" in capsys.readouterr().err


def test_notify_unit_failure_returns_nonzero_when_delivery_fails(monkeypatch) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)

    def _boom(*args, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(monitor_health.urllib.request, "urlopen", _boom)
    monkeypatch.setattr(monitor_health, "collect_unit_state", lambda unit, timeout=5.0: {})

    assert monitor_health.main(["--notify-unit-failure", "gcac-db-backup"]) == 1


def test_collect_unit_state_parses_systemctl_show(monkeypatch) -> None:
    monkeypatch.setattr(
        monitor_health.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0,
            stdout="ActiveState=failed\nResult=exit-code\nExecMainStatus=1\nInvocationID=abc\n",
            stderr="",
        ),
    )
    state = monitor_health.collect_unit_state("gcac-db-backup.service")
    assert state["Result"] == "exit-code"
    assert state["ExecMainStatus"] == "1"


def test_collect_unit_state_tolerates_missing_systemctl(monkeypatch) -> None:
    def _missing(*args, **kwargs):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(monitor_health.subprocess, "run", _missing)
    state = monitor_health.collect_unit_state("gcac-db-backup.service")
    assert "error" in state


def test_full_unit_name_accepts_template_instance_without_suffix() -> None:
    # systemd の %N（型接尾辞なし）と %n（あり）の両対応
    assert monitor_health._full_unit_name("gcac-db-backup") == "gcac-db-backup.service"
    assert (
        monitor_health._full_unit_name("gcac-db-backup.service") == "gcac-db-backup.service"
    )


# --------------------------------------------------------------------------- #
# 状態遷移の通知（task-6）: 1回だけ・復旧・抑制
# --------------------------------------------------------------------------- #
def test_first_abnormal_observation_notifies_as_initial(monkeypatch, capsys) -> None:
    """状態ファイルが無い初回の異常は、取りこぼさず1回通知する。"""
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    code, document = _run_json(["--json"], capsys)

    assert code == 1
    assert document["transition"]["kind"] == "INITIAL"
    assert document["transition"]["to"] == "DEGRADED"
    assert document["alert"]["attempted"] is True
    assert len(sent) == 1
    assert "初回" in sent[0]["payload"]["text"]


def test_repeated_identical_abnormal_notifies_only_once(monkeypatch, capsys) -> None:
    """同一異常の連続実行では通知しない（5分ごとの重複通知を止める）。"""
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    codes = []
    documents = []
    for _ in range(3):
        code, document = _run_json(["--json"], capsys)
        codes.append(code)
        documents.append(document)

    assert codes == [1, 1, 1]
    assert documents[0]["transition"]["kind"] == "INITIAL"
    assert documents[1]["transition"] is None
    assert documents[2]["transition"] is None
    assert documents[1]["alert"]["attempted"] is False
    assert "no-change" in documents[1]["alert"]["reason"]
    assert len(sent) == 1


def test_recovery_notifies_once_with_duration(monkeypatch, capsys) -> None:
    """異常→OK で復旧通知が1回だけ。3回目の OK は抑制される。"""
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)

    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)
    code_incident, _ = _run_json(["--json"], capsys)

    _install_probe(monkeypatch, local=HEALTHY_LOCAL, public=ACCESS_302)
    code_recovery, recovery = _run_json(["--json"], capsys)
    code_stable, stable = _run_json(["--json"], capsys)

    assert code_incident == 1
    assert code_recovery == 0
    assert code_stable == 0
    assert recovery["transition"]["kind"] == "RECOVERY"
    assert recovery["transition"]["from"] == "DEGRADED"
    assert recovery["transition"]["to"] == "OK"
    assert recovery["transition"]["duration_sec"] >= 0
    assert recovery["alert"]["attempted"] is True
    assert "復旧" in sent[1]["payload"]["text"]
    assert stable["transition"] is None
    assert len(sent) == 2


def test_severity_escalation_notifies_and_keeps_incident_start(monkeypatch, capsys) -> None:
    """DEGRADED→FAIL は重大度変化として1回通知し、インシデント開始時刻は保つ。"""
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    state_path = monitor_health.default_state_path()

    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)
    _run_json(["--json"], capsys)
    incident_started = json.loads(state_path.read_text(encoding="utf-8"))["incident_started_at"]

    _install_probe(
        monkeypatch,
        local=monitor_health.Probe(
            status=None, latency_ms=1.0, error="URLError/ConnectionRefusedError: refused"
        ),
        public=ACCESS_302,
    )
    code, document = _run_json(["--json"], capsys)

    assert code == 1
    assert document["status"] == "FAIL"
    assert document["transition"]["kind"] == "CHANGE"
    assert document["transition"]["from"] == "DEGRADED"
    assert document["transition"]["to"] == "FAIL"
    assert len(sent) == 2
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["incident_started_at"] == incident_started
    assert persisted["last_status"] == "FAIL"
    assert "last_ok_at" in persisted, "watchdog 用のフィールドは常に書く（値は None 可）"


def test_state_file_records_heartbeat_fields(monkeypatch, capsys) -> None:
    _install_probe(monkeypatch, local=HEALTHY_LOCAL, public=ACCESS_302)
    code, _ = _run_json(["--json"], capsys)

    assert code == 0
    state = json.loads(monitor_health.default_state_path().read_text(encoding="utf-8"))
    assert state["schema"] == 1
    assert state["last_status"] == "OK"
    assert state["last_run_at"] == state["last_ok_at"]
    assert state["consecutive"] == 1


def test_dry_run_does_not_update_state(monkeypatch, capsys) -> None:
    """手動の dry-run が heartbeat を偽装しない（watchdog を騙さない）。"""
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    code, document = _run_json(["--json", "--dry-run"], capsys)

    assert code == 1
    assert document["alert"]["reason"] == "dry-run"
    assert document["alert"]["attempted"] is False
    assert not monitor_health.default_state_path().exists()
    assert sent == []

    # 次の実実行は抑制されず INITIAL として通知される
    code_real, document_real = _run_json(["--json"], capsys)
    assert code_real == 1
    assert document_real["transition"]["kind"] == "INITIAL"
    assert len(sent) == 1


def test_state_write_failure_does_not_change_exit_code(monkeypatch, capsys, tmp_path) -> None:
    """状態ファイルに書けなくても監視結果と通知は変わらない（journal 警告のみ）。"""
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    _capture_webhook(monkeypatch)
    broken = tmp_path / "state-as-directory"
    broken.mkdir()
    monkeypatch.setenv(monitor_health.STATE_FILE_ENV, str(broken))
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)

    code = monitor_health.main(["--json"])
    captured = capsys.readouterr()

    assert code == 1
    assert json.loads(captured.out)["status"] == "DEGRADED"
    assert "状態ファイル書き込み失敗" in captured.err


def test_human_output_shows_transition(monkeypatch, capsys) -> None:
    _install_probe(monkeypatch, local=DEGRADED_LOCAL, public=ACCESS_302)
    assert monitor_health.main([]) == 1
    out = capsys.readouterr().out
    assert "TRANSITION: 初回 → DEGRADED" in out
    assert "no-change" not in out


# --------------------------------------------------------------------------- #
# watchdog（dead man's switch）
# --------------------------------------------------------------------------- #
def test_watchdog_fresh_heartbeat_is_ok(monkeypatch, capsys) -> None:
    monkeypatch.delenv(monitor_health.ALERT_ENV, raising=False)
    _write_heartbeat(monitor_health.default_state_path(), seconds_ago=10)

    code = monitor_heartbeat.main(["--json"])
    document = _json_document(capsys)

    assert code == 0
    assert document["status"] == "OK"
    assert document["heartbeat"]["stale"] is False
    assert document["heartbeat"]["age_sec"] <= 60
    assert document["alert"]["attempted"] is False


def test_watchdog_stale_heartbeat_notifies_and_exits_nonzero(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _write_heartbeat(monitor_health.default_state_path(), seconds_ago=3600)

    code = monitor_heartbeat.main(["--json"])
    document = _json_document(capsys)

    assert code == 1
    assert document["status"] == "STALE"
    assert document["heartbeat"]["stale"] is True
    assert document["alert"]["attempted"] is True
    assert len(sent) == 1
    assert "heartbeat" in sent[0]["payload"]["text"]
    assert "last_run_at" in sent[0]["payload"]["text"]


def test_watchdog_stale_without_webhook_is_warning_only(monkeypatch, capsys) -> None:
    """Webhook 未設定は通知チャネルが無いだけ。unit を failed にしない（exit 0）。"""
    monkeypatch.delenv(monitor_health.ALERT_ENV, raising=False)
    sent = _capture_webhook(monkeypatch)
    _write_heartbeat(monitor_health.default_state_path(), seconds_ago=3600)

    code = monitor_heartbeat.main([])
    captured = capsys.readouterr()

    assert code == 0
    assert sent == []
    assert "WATCHDOG" in captured.err
    assert "通知できません" in captured.err
    assert "heartbeat 失効" in captured.out


def test_watchdog_missing_state_file_is_stale(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    # フィクスチャがパスだけ設定し、ファイルは作らない
    code = monitor_heartbeat.main(["--json"])
    document = _json_document(capsys)

    assert code == 1
    assert document["status"] == "STALE"
    assert "last_run_at が無い" in document["heartbeat"]["reason"]
    assert len(sent) == 1


def test_watchdog_corrupt_state_file_is_stale(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    path = monitor_health.default_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json", encoding="utf-8")

    code = monitor_heartbeat.main(["--json"])
    document = _json_document(capsys)

    assert code == 1
    assert document["status"] == "STALE"
    assert len(sent) == 1


def test_watchdog_dry_run_does_not_send(monkeypatch, capsys) -> None:
    monkeypatch.setenv(monitor_health.ALERT_ENV, WEBHOOK)
    sent = _capture_webhook(monkeypatch)
    _write_heartbeat(monitor_health.default_state_path(), seconds_ago=3600)

    code = monitor_heartbeat.main(["--json", "--dry-run"])
    document = _json_document(capsys)

    assert code == 1, "dry-run でも失効判定は失効として返す"
    assert document["alert"]["reason"] == "dry-run"
    assert sent == []


def test_watchdog_rejects_nonpositive_max_age() -> None:
    with pytest.raises(SystemExit) as excinfo:
        monitor_heartbeat.main(["--max-age", "0"])
    assert excinfo.value.code == 2


def test_watchdog_heartbeat_within_max_age_is_fresh(monkeypatch, capsys) -> None:
    """しきい値内（monitor の次回実行待ち）は誤検知しない。"""
    monkeypatch.delenv(monitor_health.ALERT_ENV, raising=False)
    _write_heartbeat(monitor_health.default_state_path(), seconds_ago=890)
    code = monitor_heartbeat.main(["--max-age", "900", "--json"])
    document = _json_document(capsys)
    assert code == 0
    assert document["heartbeat"]["stale"] is False

