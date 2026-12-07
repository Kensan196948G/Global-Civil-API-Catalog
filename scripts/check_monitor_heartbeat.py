"""監視プロセス自体の死活監視（dead man's switch）。

Usage:
    python scripts/check_monitor_heartbeat.py [--max-age SEC] [--json] [--dry-run]
                                              [--state-file PATH]

背景:
    ``global-civil-api-catalog-monitor.timer`` が停止した・unit が壊れた・
    状態ファイルを書けなくなった場合、監視は「静かに死ぬ」。外形監視は
    サービス異常を検知できても、監視自身の停止は誰も通知しない。
    本スクリプトは monitor が更新する ``last_run_at`` を定期的に確認し、
    一定時間（既定15分）更新が無ければ Webhook へ通知する。

判定フィールド:
    * ``last_run_at`` … monitor が**実行された**時刻（死活判定に使う）
    * ``last_ok_at``  … 最後に全チェック OK だった時刻（文脈情報）
    * ``last_status`` … 最後の判定（OK / DEGRADED / FAIL）
    死活判定に ``last_ok_at`` を使うと、障害が継続している間は常に古いため
    「監視が死んだ」と誤認し、15分ごとに重複通知してしまう。実行の有無と
    サービス健全性は分けて扱う。

終了コード:
    0: heartbeat は新しい / heartbeat 失効だが Webhook 未設定で警告のみ
    1: heartbeat 失効（要確認）または通知送信失敗
    2: 引数エラー

通知が失効を検知した場合も exit 1 を返す。unit の failed 表示が運用者への
シグナルであり、OnFailure= を付けないのは monitor.service と同じ理由
（スクリプト内通知との二重通知を避ける）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.monitor_health import (  # noqa: E402
    ALERT_ENV,
    SERVICE_LABEL,
    default_state_path,
    load_state,
    parse_timestamp,
    send_alert,
)

DEFAULT_MAX_AGE_SEC = 900
STATUS_OK = "OK"
STATUS_STALE = "STALE"


def _format_age(seconds: float | None) -> str:
    if seconds is None:
        return "不明"
    total = int(max(seconds, 0))
    minutes, secs = divmod(total, 60)
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def inspect_heartbeat(
    state_path: Path, now: datetime, max_age_sec: float
) -> tuple[dict[str, Any], dict[str, Any]]:
    """状態ファイルを読み、heartbeat が新鮮かどうかを返す。"""
    state = load_state(state_path)
    heartbeat: dict[str, Any] = {
        "state_file": str(state_path),
        "last_run_at": state.get("last_run_at"),
        "last_ok_at": state.get("last_ok_at"),
        "last_status": state.get("last_status"),
        "age_sec": None,
        "max_age_sec": int(max_age_sec),
        "stale": True,
        "reason": None,
    }
    parsed = parse_timestamp(state.get("last_run_at"))
    if parsed is None:
        heartbeat["reason"] = (
            "状態ファイルに last_run_at が無い（monitor 未実行、またはファイル欠落/破損）"
        )
        return state, heartbeat

    age = max((now - parsed).total_seconds(), 0.0)
    heartbeat["age_sec"] = round(age, 1)
    if age > max_age_sec:
        heartbeat["reason"] = f"last_run_at が {int(age)}s 前（しきい値 {int(max_age_sec)}s）"
        return state, heartbeat

    heartbeat["stale"] = False
    return state, heartbeat


def build_heartbeat_text(
    heartbeat: dict[str, Any], state: dict[str, Any], now: str
) -> str:
    last_run = heartbeat.get("last_run_at") or "なし"
    age = heartbeat.get("age_sec")
    age_text = _format_age(age) if age is not None else "不明"
    lines = [
        f"🛑 [{SERVICE_LABEL}] 監視 heartbeat 失効: monitor が動いていない可能性",
        f"・last_run_at: {last_run}（{age_text} 前 / しきい値 {heartbeat['max_age_sec']}s）",
        f"・last_ok_at: {heartbeat.get('last_ok_at') or 'なし'}",
        f"・last_status: {heartbeat.get('last_status') or 'なし'}",
        f"・理由: {heartbeat.get('reason')}",
        f"・state_file: {heartbeat.get('state_file')}",
        f"・連続同一状態: {state.get('consecutive', '不明')} 回",
        f"検知時刻: {now}",
        "確認: systemctl --user status global-civil-api-catalog-monitor.timer",
        "      journalctl --user -u global-civil-api-catalog-monitor -n 50 --no-pager",
        "Runbook: docs/monitoring.md#37-監視の死活監視dead-mans-switch",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="監視プロセス自体の死活監視（heartbeat watchdog）")
    parser.add_argument(
        "--max-age",
        type=int,
        default=DEFAULT_MAX_AGE_SEC,
        help=f"heartbeat の許容経過秒（既定: {DEFAULT_MAX_AGE_SEC} = monitor 3回分）",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help=(
            "monitor の状態ファイル"
            "（既定: ~/.local/state/global-civil-api-catalog/monitor-state.json）"
        ),
    )
    parser.add_argument("--json", action="store_true", help="構造化 JSON で出力する")
    parser.add_argument("--dry-run", action="store_true", help="通知を送らない")
    args = parser.parse_args(argv)

    if args.max_age <= 0:
        parser.error("--max-age は正の整数で指定してください")

    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="seconds")
    state_path = Path(args.state_file) if args.state_file else default_state_path()
    state, heartbeat = inspect_heartbeat(state_path, now_dt, args.max_age)

    if not heartbeat["stale"]:
        document = {
            "status": STATUS_OK,
            "checked_at": now,
            "heartbeat": heartbeat,
            "alert": {"attempted": False, "ok": None, "reason": "heartbeat は新しい"},
            "text": "",
        }
        if args.json:
            print(json.dumps(document, ensure_ascii=False, indent=2))
        else:
            print(
                f"WATCHDOG: OK (heartbeat age={_format_age(heartbeat['age_sec'])} "
                f"<= {args.max_age}s)"
            )
        return 0

    text = build_heartbeat_text(heartbeat, state, now)
    if args.dry_run:
        alert: dict[str, Any] = {"attempted": False, "ok": None, "reason": "dry-run"}
    else:
        alert = send_alert(text)

    document = {
        "status": STATUS_STALE,
        "checked_at": now,
        "heartbeat": heartbeat,
        "alert": alert,
        "text": text,
    }
    if args.json:
        print(json.dumps(document, ensure_ascii=False, indent=2))
    else:
        print(text)
        if alert.get("attempted") and alert.get("ok") is True:
            print("ALERT: 送信OK")
        elif not alert.get("attempted"):
            print(f"ALERT: 送信なし（{alert.get('reason')}）", file=sys.stderr)
        else:
            print(f"ALERT: 送信失敗（{alert.get('error')}）", file=sys.stderr)

    if alert.get("attempted"):
        # 通知を試みた（成功・失敗いずれも）→ heartbeat 失効は要確認なので exit 1。
        return 1
    if args.dry_run:
        # 判定だけでも「失効」は失効。dry-run は送信しないだけで verdict は返す。
        return 1

    # Webhook 未設定（または URL 不正）は「通知チャネルが無い」だけ。
    # journal に警告を残して unit を failed にしない（monitor の unit 失敗通知と
    # 同じ方針）。判定結果は exit code ではなく journal で運用者に伝える。
    print(
        f"WATCHDOG: heartbeat 失効を検知したが通知できません（{alert.get('reason')}）。"
        f" {ALERT_ENV} を設定してください",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
