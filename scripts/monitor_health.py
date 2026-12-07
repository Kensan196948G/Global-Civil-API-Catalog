"""ローカル health と公開エンドポイントの外形監視＋Webhook アラート。

Usage:
    python scripts/monitor_health.py [--json] [--dry-run] [--timeout SEC]
    python scripts/monitor_health.py --notify-unit-failure UNIT [--dry-run]

終了コード:
    0: 全チェック OK（通知モードでは「通知を試みなかった or 成功」）
    1: いずれかが DEGRADED / FAIL（＝運用者の確認が必要）
    2: 引数エラー

設計方針:

* 公開URLは Cloudflare Access で保護されているため、未認証では **302**
  （ログイン画面へのリダイレクト）が正常応答である。``curl -L`` 相当の
  リダイレクト追従をすると Access のログイン画面 **200** を取りに行き、
  オリジン停止を「正常」と誤認する。したがって本スクリプトは追従しない
  opener を使い、3xx を「到達OK」として判定する。
* 「応答が無い（FAIL）」と「応答はあるが不健全（DEGRADED）」を区別する。
  前者はプロセス停止・ネットワーク断、後者は DB 障害など依存先の異常で、
  運用者の初動が異なる（2026-08 の障害はこの区別が無く見逃された）。
* 通知の失敗は監視結果を変えない。Webhook が落ちていても exit code は
  健康状態だけで決める（監視を通知基盤の可用性に依存させない）。
* Webhook URL は **環境変数専用**。CLI 引数で受けると ``ps`` と journal に
  残るため受け付けない。
* **通知は状態遷移時のみ**（2026-12-07 task-6）。状態ファイルに前回の
  判定を保存し、OK→異常（INCIDENT）/ 異常→OK（RECOVERY）/ 異常→異常の
  重大度変化（CHANGE）でのみ通知する。同一状態が続く間は通知しない
  （5分ごとの重複通知を止める）。初回実行が異常なら INCIDENT として通知する。
* 状態ファイルは watchdog の死活確認にも使う。``--dry-run`` は通知も
  状態更新もしない（手動確認が監視の心拍を偽装しないように）。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_LOCAL_URL = "http://127.0.0.1:49232"
DEFAULT_PUBLIC_URL = "https://api.mirai-dx-platform.com"
DEFAULT_TIMEOUT = 10.0
LOCAL_HEALTH_PATH = "/api/v1/health"

ALERT_ENV = "CATALOG_ALERT_WEBHOOK_URL"
SERVICE_LABEL = "global-civil-api-catalog"
USER_AGENT = "gcac-monitor/1.0 (+https://api.mirai-dx-platform.com)"
MAX_BODY_BYTES = 8192

# 状態ファイル: 「前回の判定」を保存し、遷移時だけ通知するためのもの。
# 監視のたびに last_run_at を更新するので、watchdog の死活確認にも使う。
STATE_FILE_ENV = "CATALOG_MONITOR_STATE"
DEFAULT_STATE_FILE = (
    Path.home() / ".local" / "state" / "global-civil-api-catalog" / "monitor-state.json"
)

TRANSITION_INITIAL = "INITIAL"
TRANSITION_INCIDENT = "INCIDENT"
TRANSITION_RECOVERY = "RECOVERY"
TRANSITION_CHANGE = "CHANGE"

STATUS_OK = "OK"
STATUS_DEGRADED = "DEGRADED"
STATUS_FAIL = "FAIL"
_SEVERITY = {STATUS_OK: 0, STATUS_DEGRADED: 1, STATUS_FAIL: 2}

# Cloudflare Access / Cloudflare エッジが「オリジンまで到達した」ことを示す
# ステータス。302 は Access 未認証時のログインリダイレクトで、正常である。
PUBLIC_REACHABLE = frozenset({200, 301, 302, 401, 403})


@dataclass(frozen=True)
class Probe:
    """1 URL への GET 結果。``status is None`` は「応答が無かった」。"""

    status: int | None
    body: str = ""
    latency_ms: float = 0.0
    error: str | None = None


@dataclass(frozen=True)
class Check:
    name: str
    url: str
    status: str
    http_status: int | None
    detail: str
    latency_ms: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "status": self.status,
            "http_status": self.http_status,
            "detail": self.detail,
            "latency_ms": round(self.latency_ms, 1),
        }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """3xx を HTTPError として返し、リダイレクトを追従しない。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _elapsed_ms(started: float) -> float:
    return (time.monotonic() - started) * 1000.0


def _describe_error(exc: BaseException) -> str:
    """例外を1行に要約する。URLError は reason まで出さないと原因が分からない。"""
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        reason = exc.reason
        text = f"URLError/{type(reason).__name__}: {reason}"
    else:
        text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= 200 else text[:197] + "..."


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_json(text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    """リダイレクト非追従の opener を作る。ループバックだけはプロキシを迂回する。

    HTTP(S)_PROXY が設定された環境では urllib がループバック宛の接続まで
    プロキシへ送り、接続拒否が 502 に化けて「API は応答・内部異常（DEGRADED）」
    と誤分類される。ローカル health は egress プロキシと無関係なので直接叩く。
    """
    handlers: list[Any] = [_NoRedirectHandler()]
    host = urllib.parse.urlsplit(url).hostname or ""
    if host in _LOOPBACK_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def probe_http(url: str, timeout: float = DEFAULT_TIMEOUT) -> Probe:
    """GET してステータスと本文を返す。失敗も例外にせず Probe に畳み込む。"""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    started = time.monotonic()
    try:
        with _build_opener(url).open(request, timeout=timeout) as response:
            status = response.status
            body = response.read(MAX_BODY_BYTES).decode("utf-8", "replace")
        return Probe(status=status, body=body, latency_ms=_elapsed_ms(started))
    except urllib.error.HTTPError as exc:
        # 4xx/5xx/3xx も「応答」。本文を読めない場合だけ空にする。
        try:
            body = exc.read(MAX_BODY_BYTES).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 本文が無いだけ。コードは残す。
            body = ""
        return Probe(status=exc.code, body=body, latency_ms=_elapsed_ms(started))
    except Exception as exc:  # noqa: BLE001 - CLI は失敗を分類する責任がある
        return Probe(status=None, latency_ms=_elapsed_ms(started), error=_describe_error(exc))


def evaluate_local(name: str, url: str, probe: Probe) -> Check:
    """ローカル ``/api/v1/health``（DB 依存）を判定する。

    200 + status=ok + database=ok のみ OK。応答が返っているのに DB が
    unavailable なら DEGRADED、そもそも応答が無ければ FAIL。
    """
    if probe.status is None or probe.error:
        return Check(
            name=name,
            url=url,
            status=STATUS_FAIL,
            http_status=probe.status,
            detail=f"応答なし（{probe.error or 'unknown'}）",
            latency_ms=probe.latency_ms,
        )

    payload = _parse_json(probe.body)
    state = payload.get("status")
    database = payload.get("database")
    if probe.status == 200 and state == "ok" and database == "ok":
        return Check(
            name,
            url,
            STATUS_OK,
            probe.status,
            "HTTP 200 status=ok database=ok",
            probe.latency_ms,
        )
    if database is not None and database != "ok":
        return Check(
            name,
            url,
            STATUS_DEGRADED,
            probe.status,
            f"HTTP {probe.status} database={database}（API は稼働・DB 層が異常）",
            probe.latency_ms,
        )
    if probe.status >= 500:
        return Check(
            name,
            url,
            STATUS_DEGRADED,
            probe.status,
            f"HTTP {probe.status}（API は応答・内部異常）",
            probe.latency_ms,
        )
    return Check(
        name,
        url,
        STATUS_DEGRADED,
        probe.status,
        f"HTTP {probe.status} 想定外の応答（status/database を解釈できない）",
        probe.latency_ms,
    )


def evaluate_public(name: str, url: str, probe: Probe) -> Check:
    """公開エンドポイント（Cloudflare Access 保護下）を判定する。

    200/301/302/401/403 は「エッジまで到達した」正常応答。5xx・接続失敗・
    タイムアウトは異常。それ以外（404/429 等）はエッジは応答しているが
    経路・設定の確認が要るため DEGRADED。
    """
    if probe.status is None or probe.error:
        return Check(
            name=name,
            url=url,
            status=STATUS_FAIL,
            http_status=probe.status,
            detail=f"応答なし（{probe.error or 'unknown'}）",
            latency_ms=probe.latency_ms,
        )
    if probe.status in PUBLIC_REACHABLE:
        reason = {
            200: "HTTP 200",
            301: "HTTP 301 到達OK（恒久リダイレクト）",
            302: "HTTP 302 到達OK（Cloudflare Access のログインリダイレクト）",
            401: "HTTP 401 到達OK（Access 未認証）",
            403: "HTTP 403 到達OK（Access 拒否＝エッジ到達）",
        }[probe.status]
        return Check(name, url, STATUS_OK, probe.status, reason, probe.latency_ms)
    if probe.status >= 500:
        return Check(
            name,
            url,
            STATUS_FAIL,
            probe.status,
            f"HTTP {probe.status}（5xx: エッジ到達後の異常）",
            probe.latency_ms,
        )
    return Check(
        name,
        url,
        STATUS_DEGRADED,
        probe.status,
        f"HTTP {probe.status} 想定外の応答（エッジ到達済み・経路/設定を確認）",
        probe.latency_ms,
    )


def _normalise_url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        raise ValueError("URL が空です")
    if not value.startswith(("http://", "https://")):
        raise ValueError(f"http(s):// で始まる URL を指定してください: {value!r}")
    return value.rstrip("/")


def _local_health_url(base: str) -> str:
    url = _normalise_url(base)
    if url.endswith(LOCAL_HEALTH_PATH):
        return url
    return f"{url}{LOCAL_HEALTH_PATH}"


def run_checks(
    *,
    local_url: str = DEFAULT_LOCAL_URL,
    public_url: str = DEFAULT_PUBLIC_URL,
    timeout: float = DEFAULT_TIMEOUT,
    check_local: bool = True,
    check_public: bool = True,
) -> list[Check]:
    checks: list[Check] = []
    if check_local:
        url = _local_health_url(local_url)
        checks.append(evaluate_local("local_api", url, probe_http(url, timeout=timeout)))
    if check_public:
        url = _normalise_url(public_url)
        checks.append(evaluate_public("public_edge", url, probe_http(url, timeout=timeout)))
    return checks


def overall_status(checks: list[Check]) -> str:
    if not checks:
        return STATUS_FAIL
    worst = max(checks, key=lambda check: _SEVERITY.get(check.status, 99))
    return worst.status


# --------------------------------------------------------------------------- #
# 状態ファイルと遷移判定（task-6）
# --------------------------------------------------------------------------- #
def default_state_path() -> Path:
    """状態ファイルのパス。環境変数 > 既定（~/.local/state/...）。"""
    override = (os.environ.get(STATE_FILE_ENV) or "").strip()
    return Path(override) if override else DEFAULT_STATE_FILE


def parse_timestamp(value: Any) -> datetime | None:
    """ISO 8601（Z 終端・オフセットなし UTC）を aware datetime に揃える。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def load_state(path: Path) -> dict[str, Any]:
    """前回状態を読む。無い・壊れている場合は「初回」として扱う。"""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def save_state(path: Path, state: dict[str, Any]) -> tuple[bool, str | None]:
    """原子的に保存する（tmp + os.replace）。失敗しても監視結果は変えない。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, None


def compute_transition(previous: str | None, status: str) -> dict[str, Any] | None:
    """前回→今回の遷移。同一状態なら None（＝通知しない）。"""
    if previous is None:
        return {"from": None, "to": status, "kind": TRANSITION_INITIAL}
    if previous == status:
        return None
    if previous == STATUS_OK:
        kind = TRANSITION_INCIDENT
    elif status == STATUS_OK:
        kind = TRANSITION_RECOVERY
    else:
        kind = TRANSITION_CHANGE
    return {"from": previous, "to": status, "kind": kind}


def update_state(
    state: dict[str, Any], status: str, now: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """状態ファイルの次版と遷移を返す。時刻は監視実行時刻（UTC ISO）。"""
    previous = state.get("last_status")
    if not isinstance(previous, str):
        previous = None
    transition = compute_transition(previous, status)
    now_dt = parse_timestamp(now)

    updated: dict[str, Any] = {
        "schema": 1,
        "last_run_at": now,
        "last_ok_at": now if status == STATUS_OK else state.get("last_ok_at"),
        "last_status": status,
        "previous_status": previous,
        "consecutive": (int(state.get("consecutive") or 0) + 1) if previous == status else 1,
        "changed_at": state.get("changed_at") or now,
        "incident_started_at": state.get("incident_started_at"),
        "last_recovery_at": state.get("last_recovery_at"),
        "last_recovery_duration_sec": state.get("last_recovery_duration_sec"),
    }

    if transition is not None:
        transition = {**transition, "at": now}
        updated["changed_at"] = now
        if transition["kind"] == TRANSITION_RECOVERY:
            started = parse_timestamp(updated.get("incident_started_at"))
            if started is not None and now_dt is not None:
                duration = max(int((now_dt - started).total_seconds()), 0)
                transition["duration_sec"] = duration
                updated["last_recovery_duration_sec"] = duration
            updated["incident_started_at"] = None
            updated["last_recovery_at"] = now
        elif status != STATUS_OK and (
            previous in (None, STATUS_OK) or not updated.get("incident_started_at")
        ):
            # 新しいインシデントの開始。異常→異常の重大度変化では開始時刻を保つ。
            updated["incident_started_at"] = now

    return updated, transition


def should_notify(transition: dict[str, Any] | None, status: str) -> bool:
    """通知するのは「状態が変わった時」だけ。初回の正常観測は通知しない。"""
    if transition is None:
        return False
    if transition["kind"] == TRANSITION_INITIAL and status == STATUS_OK:
        return False
    return True


def _format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "不明"
    total = int(max(seconds, 0))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _icon(status: str) -> str:
    return {STATUS_OK: "✅", STATUS_DEGRADED: "⚠️", STATUS_FAIL: "🚨"}.get(status, "❓")


def build_alert_text(
    status: str, checks: list[Check], now: str, transition: dict[str, Any] | None = None
) -> str:
    lines = [f"{_icon(status)} [{SERVICE_LABEL}] 監視アラート: {status}"]
    if transition is not None:
        source = transition.get("from") or "初回"
        lines.append(f"・遷移: {source} → {transition['to']}（{transition['kind']}）")
    for check in checks:
        lines.append(f"・{check.name}: {check.status} — {check.detail} ({check.url})")
    lines.append(f"検知時刻: {now}")
    lines.append("確認: journalctl --user -u global-civil-api-catalog-monitor -n 50 --no-pager")
    lines.append("Runbook: docs/monitoring.md#4-障害対応フローインシデント手順")
    return "\n".join(lines)


def build_recovery_text(
    status: str, checks: list[Check], now: str, transition: dict[str, Any]
) -> str:
    lines = [f"✅ [{SERVICE_LABEL}] 監視が復旧しました: {status}"]
    lines.append(f"・遷移: {transition.get('from') or '異常'} → {status}（RECOVERY）")
    if transition.get("duration_sec") is not None:
        lines.append(f"・異常継続時間: {_format_duration(transition['duration_sec'])}")
    for check in checks:
        lines.append(f"・{check.name}: {check.status} — {check.detail} ({check.url})")
    lines.append(f"復旧時刻: {now}")
    lines.append("Runbook: docs/monitoring.md#4-障害対応フローインシデント手順")
    return "\n".join(lines)


def build_unit_failure_text(unit: str, state: dict[str, str], now: str) -> str:
    lines = [f"🚨 [{SERVICE_LABEL}] unit 失敗: {unit}"]
    for key in ("ActiveState", "Result", "ExecMainStatus", "InvocationID"):
        if state.get(key):
            lines.append(f"・{key}={state[key]}")
    if state.get("error"):
        lines.append(f"・状態取得失敗: {state['error']}")
    lines.append(f"検知時刻: {now}")
    lines.append(f"直近ログ: journalctl --user -u {unit} -n 50 --no-pager")
    lines.append("Runbook: docs/monitoring.md#4-障害対応フローインシデント手順")
    return "\n".join(lines)


def send_alert(text: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Webhook へ ``{"text": ...}`` を POST する。**例外を送出しない**。

    返り値は通知の試行結果。失敗しても監視結果（exit code）は変えない。
    """
    url = (os.environ.get(ALERT_ENV) or "").strip()
    if not url:
        return {"attempted": False, "ok": None, "reason": f"{ALERT_ENV} 未設定"}
    if not url.startswith(("http://", "https://")):
        return {
            "attempted": False,
            "ok": None,
            "reason": f"{ALERT_ENV} の形式が不正（http(s):// でない）",
        }

    payload = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(MAX_BODY_BYTES)
            status = getattr(response, "status", 200)
        if 200 <= status < 300:
            return {"attempted": True, "ok": True, "http_status": status}
        return {
            "attempted": True,
            "ok": False,
            "http_status": status,
            "error": f"HTTP {status}",
        }
    except Exception as exc:  # noqa: BLE001 - 通知失敗で監視を落とさない
        return {"attempted": True, "ok": False, "error": _describe_error(exc)}


def collect_unit_state(unit: str, timeout: float = 5.0) -> dict[str, str]:
    """失敗した unit の状態を best-effort で集める。取れなくても通知は続行する。"""
    command = [
        "systemctl",
        "--user",
        "show",
        unit,
        "--no-pager",
        "--property=ActiveState",
        "--property=Result",
        "--property=ExecMainStatus",
        "--property=InvocationID",
    ]
    try:
        completed = subprocess.run(  # noqa: S603 - 固定引数・ユーザー入力なし
            command, capture_output=True, text=True, timeout=timeout, check=False
        )
    except Exception as exc:  # noqa: BLE001 - systemctl 未搭載/権限なしでも通知する
        return {"error": _describe_error(exc)}
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip()[:200]
        return {"error": f"systemctl exit {completed.returncode}: {detail}"}
    state: dict[str, str] = {}
    for line in (completed.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            state[key.strip()] = value.strip()
    return state


def _full_unit_name(unit: str) -> str:
    """``%i``（型接尾辞なし）と ``%n``（あり）のどちらでも完全名に揃える。"""
    unit = (unit or "").strip()
    return unit if "." in unit else f"{unit}.service"


def notify_unit_failure(
    unit: str, *, dry_run: bool = False, as_json: bool = False, timeout: float = DEFAULT_TIMEOUT
) -> int:
    """``OnFailure=`` から呼ばれる通知モード。

    Webhook 未設定は「通知チャネルが無い」だけなので静かに成功扱い（exit 0）。
    POST を試みて失敗した場合のみ非 0（＝アラート配送の異常を運用者に見せる）。
    """
    full = _full_unit_name(unit)
    state = collect_unit_state(full)
    text = build_unit_failure_text(full, state, _now_iso())
    if dry_run:
        result: dict[str, Any] = {"attempted": False, "ok": None, "reason": "dry-run"}
    else:
        result = send_alert(text, timeout=timeout)

    document = {
        "status": "ALERT",
        "mode": "notify-unit-failure",
        "unit": full,
        "unit_state": state,
        "checked_at": _now_iso(),
        "alert": result,
        "text": text,
    }
    if as_json:
        print(json.dumps(document, ensure_ascii=False, indent=2))
    else:
        print(text)
        if result.get("ok") is True:
            print("ALERT: 送信OK")
        elif not result.get("attempted"):
            print(f"ALERT: 送信なし（{result.get('reason')}）", file=sys.stderr)
        else:
            print(f"ALERT: 送信失敗（{result.get('error')}）", file=sys.stderr)

    if result.get("ok") is True or not result.get("attempted"):
        return 0
    return 1


def _format_human(document: dict[str, Any]) -> str:
    width = max((len(check["name"]) for check in document["checks"]), default=10)
    lines = []
    for check in document["checks"]:
        lines.append(
            f"[{check['status']:<8}] {check['name']:<{width}}  "
            f"{check['detail']} ({check['http_status']}, {check['latency_ms']}ms)"
        )
    lines.append(f"MONITOR: {document['status']}")
    transition = document.get("transition")
    if transition is not None:
        source = transition.get("from") or "初回"
        lines.append(f"TRANSITION: {source} → {transition['to']}（{transition['kind']}）")
    if document["alert"].get("attempted"):
        lines.append("ALERT: 送信" + ("OK" if document["alert"].get("ok") else "失敗"))
    elif document["status"] != STATUS_OK:
        lines.append(f"ALERT: 送信なし（{document['alert'].get('reason')}）")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ローカル health と公開エンドポイントの外形監視（異常時 Webhook 通知）"
    )
    parser.add_argument("--local-url", default=DEFAULT_LOCAL_URL,
                        help=f"ローカル API のベースURL (既定: {DEFAULT_LOCAL_URL})")
    parser.add_argument("--public-url", default=DEFAULT_PUBLIC_URL,
                        help=f"公開URL (既定: {DEFAULT_PUBLIC_URL})")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help=f"1 リクエストのタイムアウト秒 (既定: {DEFAULT_TIMEOUT})")
    parser.add_argument("--no-local", dest="check_local", action="store_false",
                        help="ローカル health を検査しない")
    parser.add_argument("--no-public", dest="check_public", action="store_false",
                        help="公開URLを検査しない")
    parser.add_argument("--json", action="store_true", help="構造化 JSON で出力する")
    parser.add_argument("--dry-run", action="store_true",
                        help="通知を送らず、状態ファイルも更新しない")
    parser.add_argument(
        "--state-file",
        default=None,
        help=f"前回状態の保存先（既定: {DEFAULT_STATE_FILE} / 環境変数 {STATE_FILE_ENV}）",
    )
    parser.add_argument(
        "--notify-unit-failure",
        metavar="UNIT",
        default=None,
        help="systemd の OnFailure= から呼ぶ通知モード（監視は行わない）",
    )
    args = parser.parse_args(argv)

    if args.notify_unit_failure:
        return notify_unit_failure(
            args.notify_unit_failure,
            dry_run=args.dry_run,
            as_json=args.json,
            timeout=args.timeout,
        )

    if not args.check_local and not args.check_public:
        parser.error("--no-local と --no-public を同時に指定すると検査項目がありません")
    try:
        checks = run_checks(
            local_url=args.local_url,
            public_url=args.public_url,
            timeout=args.timeout,
            check_local=args.check_local,
            check_public=args.check_public,
        )
    except ValueError as exc:
        parser.error(str(exc))

    status = overall_status(checks)
    now = _now_iso()
    state_path = Path(args.state_file) if args.state_file else default_state_path()
    state = load_state(state_path)
    new_state, transition = update_state(state, status, now)
    notify = should_notify(transition, status)

    if notify and transition is not None and transition["kind"] == TRANSITION_RECOVERY:
        text = build_recovery_text(status, checks, now, transition)
    elif notify:
        text = build_alert_text(status, checks, now, transition)
    else:
        text = ""

    if not notify:
        if status == STATUS_OK:
            reason = "healthy（同一状態が継続）"
        else:
            reason = "no-change（同一状態が継続）"
        alert: dict[str, Any] = {"attempted": False, "ok": None, "reason": reason}
    elif args.dry_run:
        alert = {"attempted": False, "ok": None, "reason": "dry-run", "text": text}
    else:
        alert = send_alert(text, timeout=args.timeout)

    # 通知の有無にかかわらず状態を更新する（watchdog の心拍は「実行された」こと）。
    # --dry-run は手動確認が心拍を偽装しないよう、読み取りだけで終える。
    if not args.dry_run:
        saved, save_error = save_state(state_path, new_state)
        if not saved:
            print(
                f"STATE: 状態ファイル書き込み失敗（監視結果は変えない）: {save_error}",
                file=sys.stderr,
            )

    document = {
        "status": status,
        "checked_at": now,
        "checks": [check.as_dict() for check in checks],
        "alert": alert,
        "transition": transition,
    }
    if args.json:
        print(json.dumps(document, ensure_ascii=False, indent=2))
    else:
        print(_format_human(document))

    if status != STATUS_OK:
        print(f"MONITOR: {status}（運用手順: docs/monitoring.md）", file=sys.stderr)
        if alert.get("attempted") and alert.get("ok") is not True:
            print(f"ALERT: 通知失敗（監視結果は変えない）: {alert.get('error')}", file=sys.stderr)
        elif not alert.get("attempted"):
            print(f"ALERT: 送信なし（{alert.get('reason')}）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
