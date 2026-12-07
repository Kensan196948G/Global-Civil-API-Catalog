"""GET 専用の負荷試験ハーネス（stdlib のみ）と SLO 判定。

目的:

* デモスタック（既定 ``http://127.0.0.1:49331``）に対して、指定した同時数・
  継続時間で GET を流し、p50/p95/p99・RPS・エラー率・ステータス分布を実測する。
* 結果を JSON と Markdown で出力し、``docs/slo.md`` の受け入れ基準
  （読み取り p95 ≤ 300ms / エラー率 < 1%）をその場で判定する。

安全弁（本番を壊さないための設計）:

* ``--allow-production`` を付けない限り、**非ループバックの URL へは接続しない**
  （demo/LAN の別ホストも拒否）。同時数も 10 までに制限する。
* ``--allow-production`` を付けた場合も、``--base-url`` の**明示が必須**で、
  同時数 5・継続時間 10 秒以内のスモークしか許可しない。
* 送るのは GET のみ。書込・削除・状態変更は一切行わない。

実行例:

    # デモスタックに 10 同時 × 30 秒
    python scripts/load_test.py --concurrency 10 --duration 30 \
        --json-out reports/quality/load-test.json --md-out reports/quality/load-test.md

    # 本番スモーク（明示・最大 5 同時 / 10 秒）
    python scripts/load_test.py --base-url https://api.mirai-dx-platform.com \
        --allow-production --concurrency 5 --duration 10
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import platform
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_BASE_URL = "http://127.0.0.1:49331"
DEFAULT_PATHS = ("/api/health", "/api/catalog", "/api/metadata")
DEFAULT_CONCURRENCY = 10
DEFAULT_DURATION = 30.0
DEFAULT_WARMUP = 2.0
DEFAULT_TIMEOUT = 10.0
DEFAULT_SLO_P95_MS = 300.0
DEFAULT_SLO_ERROR_RATE = 0.01

# 非本番（ループバック）で許可する上限。
MAX_CONCURRENCY = 10
# --allow-production 時のスモーク上限（docs/slo.md / task-9 の受入基準）。
PRODUCTION_MAX_CONCURRENCY = 5
PRODUCTION_MAX_DURATION = 10.0
USER_AGENT = "gcac-load-test/1.0 (+https://api.mirai-dx-platform.com)"


@dataclass
class Sample:
    """1 リクエストの実測値。status が None ならトランスポートエラー。"""

    path: str
    latency_ms: float
    status: int | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 400


@dataclass
class _Worker:
    """1 スレッド分の接続とサンプル蓄積。"""

    base_url: str
    timeout: float
    samples: list[Sample] = field(default_factory=list)

    def __post_init__(self) -> None:
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(f"invalid base URL: {self.base_url!r}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port
        self._prefix = parsed.path.rstrip("/")
        self._conn: http.client.HTTPConnection | None = None

    def _new_connection(self) -> http.client.HTTPConnection:
        connection_class = (
            http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
        )
        return connection_class(self._host, self._port, timeout=self.timeout)

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001 - close 失敗は無視してよい
                pass
            self._conn = None

    def get(self, path: str) -> Sample:
        """1 回の GET。keep-alive 切断時のみ 1 回だけ再接続して再試行する。"""
        target = f"{self._prefix}{path}"
        last_error = ""
        for attempt in range(2):
            started = time.perf_counter()
            try:
                if self._conn is None:
                    self._conn = self._new_connection()
                self._conn.request(
                    "GET",
                    target,
                    headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
                )
                response = self._conn.getresponse()
                response.read()  # ボディを読み切って接続を再利用可能にする
                return Sample(
                    path=path,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    status=response.status,
                )
            except (http.client.HTTPException, OSError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                self.close()
                if attempt == 1:
                    break
                # サーバ側 keep-alive 終了による切断は 1 回だけ再試行する。
                continue
        return Sample(
            path=path,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            error=last_error or "unknown error",
        )


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_target(
    base_url: str,
    *,
    concurrency: int,
    duration: float,
    allow_production: bool,
    base_url_explicit: bool,
) -> list[str]:
    """実行前の安全弁。問題があればエラーメッセージのリストを返す（空なら実行可）。"""
    errors: list[str] = []
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        errors.append(f"invalid --base-url: {base_url!r}（http(s)://host 形式で指定）")
        return errors

    if concurrency < 1:
        errors.append("--concurrency は 1 以上")
    if duration <= 0:
        errors.append("--duration は 0 より大きい秒数")
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        errors.append(f"--base-url のポートが不正: {parsed.port}")
    if allow_production:
        if not base_url_explicit:
            errors.append(
                "--allow-production には --base-url の明示が必要（既定のデモURLでは実行しない）"
            )
        if concurrency > PRODUCTION_MAX_CONCURRENCY:
            errors.append(
                f"--allow-production 時の同時数は {PRODUCTION_MAX_CONCURRENCY} まで"
                f"（指定: {concurrency}）"
            )
        if duration > PRODUCTION_MAX_DURATION:
            errors.append(
                f"--allow-production 時の継続時間は {PRODUCTION_MAX_DURATION:g} 秒まで"
                f"（指定: {duration:g}）"
            )
    else:
        if not _is_loopback(parsed.hostname):
            errors.append(
                "非ループバックのターゲットには --allow-production が必要"
                f"（host: {parsed.hostname}）"
            )
        if concurrency > MAX_CONCURRENCY:
            errors.append(
                f"同時数は {MAX_CONCURRENCY} まで（--allow-production 無し）。指定: {concurrency}"
            )
    return errors


def percentile(sorted_values: list[float], percent: float) -> float:
    """線形補間パーセンタイル（numpy の linear 相当）。空なら 0.0。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (len(sorted_values) - 1) * (percent / 100.0)
    lower = int(rank)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = rank - lower
    return float(sorted_values[lower] * (1.0 - weight) + sorted_values[upper] * weight)


def _latency_stats(latencies: list[float]) -> dict[str, float]:
    if not latencies:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "mean": 0.0, "min": 0.0, "max": 0.0}
    ordered = sorted(latencies)
    return {
        "p50": round(percentile(ordered, 50), 2),
        "p95": round(percentile(ordered, 95), 2),
        "p99": round(percentile(ordered, 99), 2),
        "mean": round(sum(ordered) / len(ordered), 2),
        "min": round(ordered[0], 2),
        "max": round(ordered[-1], 2),
    }


def _summarize(samples: list[Sample], duration: float) -> dict[str, Any]:
    total = len(samples)
    ok_samples = [sample for sample in samples if sample.ok]
    errors = total - len(ok_samples)
    latencies = [sample.latency_ms for sample in ok_samples]
    status_distribution: dict[str, int] = {}
    for sample in samples:
        key = str(sample.status) if sample.status is not None else "error"
        status_distribution[key] = status_distribution.get(key, 0) + 1
    return {
        "requests": {
            "total": total,
            "success": len(ok_samples),
            "errors": errors,
            "error_rate": round(errors / total, 6) if total else 0.0,
        },
        "rps": round(total / duration, 2) if duration > 0 else 0.0,
        "latency_ms": _latency_stats(latencies),
        "status_distribution": dict(sorted(status_distribution.items())),
    }


def run_load(
    base_url: str,
    paths: list[str],
    *,
    concurrency: int,
    duration: float,
    timeout: float = DEFAULT_TIMEOUT,
    warmup: float = DEFAULT_WARMUP,
) -> dict[str, Any]:
    """同時 concurrency で duration 秒間 GET を流し、実測結果を返す。"""
    if warmup > 0:
        # ウォームアップは同じ負荷パターンで流し、結果は捨てる（JIT・ページキャッシュ等）。
        run_load(
            base_url,
            paths,
            concurrency=concurrency,
            duration=warmup,
            timeout=timeout,
            warmup=0.0,
        )

    barrier = threading.Barrier(concurrency)
    workers: list[_Worker] = []
    threads: list[threading.Thread] = []

    def _run(worker: _Worker, index: int) -> None:
        barrier.wait(timeout=timeout + 5.0)
        deadline = time.monotonic() + duration
        cursor = index
        while time.monotonic() < deadline:
            worker.samples.append(worker.get(paths[cursor % len(paths)]))
            cursor += 1

    for index in range(concurrency):
        worker = _Worker(base_url=base_url, timeout=timeout)
        workers.append(worker)
        thread = threading.Thread(target=_run, args=(worker, index), daemon=True)
        threads.append(thread)

    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.monotonic() - started

    samples: list[Sample] = []
    for worker in workers:
        worker.close()
        samples.extend(worker.samples)

    summary = _summarize(samples, elapsed)
    by_path: dict[str, Any] = {}
    for path in paths:
        path_samples = [sample for sample in samples if sample.path == path]
        by_path[path] = _summarize(path_samples, elapsed)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "target": {
            "base_url": base_url,
            "paths": list(paths),
            "concurrency": concurrency,
            "duration_s": duration,
            "warmup_s": warmup,
            "timeout_s": timeout,
        },
        "elapsed_s": round(elapsed, 2),
        "requests": summary["requests"],
        "rps": summary["rps"],
        "latency_ms": summary["latency_ms"],
        "status_distribution": summary["status_distribution"],
        "by_path": by_path,
        "environment": {"python": platform.python_version(), "platform": platform.platform()},
    }


def evaluate_slo(
    result: dict[str, Any],
    *,
    p95_limit_ms: float = DEFAULT_SLO_P95_MS,
    error_rate_limit: float = DEFAULT_SLO_ERROR_RATE,
) -> dict[str, Any]:
    """docs/slo.md の読み取り SLO に対する合否を判定する。"""
    p95 = float(result["latency_ms"]["p95"])
    error_rate = float(result["requests"]["error_rate"])
    checks = {
        "p95_latency_ms": {
            "value": p95,
            "limit": p95_limit_ms,
            "passed": p95 <= p95_limit_ms,
        },
        "error_rate": {
            "value": error_rate,
            "limit": error_rate_limit,
            "passed": error_rate < error_rate_limit,
        },
    }
    return {**checks, "passed": all(check["passed"] for check in checks.values())}


def build_markdown(result: dict[str, Any], slo: dict[str, Any]) -> str:
    target = result["target"]
    latency = result["latency_ms"]
    requests = result["requests"]
    lines = [
        "# 負荷試験結果",
        "",
        f"- 実行: {result['generated_at']}",
        f"- 対象: `{target['base_url']}`",
        f"- パス: {', '.join(f'`{path}`' for path in target['paths'])}",
        f"- 同時数: {target['concurrency']} / 継続: {target['duration_s']}秒"
        f" / ウォームアップ: {target['warmup_s']}秒",
        f"- 実測継続: {result['elapsed_s']}秒",
        "",
        "## 総合",
        "",
        "| 指標 | 値 |",
        "| --- | --- |",
        f"| 総リクエスト | {requests['total']} |",
        f"| 成功 | {requests['success']} |",
        f"| エラー | {requests['errors']} |",
        f"| エラー率 | {requests['error_rate'] * 100:.2f}% |",
        f"| RPS | {result['rps']} |",
        f"| p50 | {latency['p50']} ms |",
        f"| p95 | {latency['p95']} ms |",
        f"| p99 | {latency['p99']} ms |",
        f"| mean | {latency['mean']} ms |",
        f"| max | {latency['max']} ms |",
        "",
        "## ステータス分布",
        "",
        "| ステータス | 件数 |",
        "| --- | --- |",
    ]
    for status, count in result["status_distribution"].items():
        lines.append(f"| {status} | {count} |")

    lines += [
        "",
        "## パス別",
        "",
        "| パス | 総数 | エラー率 | p50 | p95 | p99 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for path, summary in result["by_path"].items():
        lines.append(
            f"| `{path}` | {summary['requests']['total']} "
            f"| {summary['requests']['error_rate'] * 100:.2f}% "
            f"| {summary['latency_ms']['p50']} ms "
            f"| {summary['latency_ms']['p95']} ms "
            f"| {summary['latency_ms']['p99']} ms |"
        )

    lines += [
        "",
        "## SLO 判定（docs/slo.md）",
        "",
        "| 項目 | 実測 | 基準 | 判定 |",
        "| --- | --- | --- | --- |",
        f"| 読み取り p95 | {slo['p95_latency_ms']['value']} ms "
        f"| ≤ {slo['p95_latency_ms']['limit']:g} ms "
        f"| {'PASS' if slo['p95_latency_ms']['passed'] else 'FAIL'} |",
        f"| エラー率 | {slo['error_rate']['value'] * 100:.2f}% "
        f"| < {slo['error_rate']['limit'] * 100:g}% "
        f"| {'PASS' if slo['error_rate']['passed'] else 'FAIL'} |",
        "",
        f"**総合判定: {'PASS' if slo['passed'] else 'FAIL'}**",
        "",
    ]
    return "\n".join(lines)


def _parse_paths(raw: str | None) -> list[str]:
    if not raw:
        return list(DEFAULT_PATHS)
    paths = [path.strip() for path in raw.split(",") if path.strip()]
    return paths or list(DEFAULT_PATHS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GET 専用の負荷試験（デモスタック既定）")
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"対象のベースURL（既定: {DEFAULT_BASE_URL}）",
    )
    parser.add_argument(
        "--paths",
        default=None,
        help=f"GET するパス（カンマ区切り、既定: {','.join(DEFAULT_PATHS)}）",
    )
    parser.add_argument(
        "--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="同時数（既定: 10）"
    )
    parser.add_argument(
        "--duration", type=float, default=DEFAULT_DURATION, help="継続秒（既定: 30）"
    )
    parser.add_argument(
        "--warmup", type=float, default=DEFAULT_WARMUP, help="ウォームアップ秒（既定: 2）"
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="1リクエスト秒")
    parser.add_argument(
        "--allow-production",
        action="store_true",
        help="本番スモークを許可（--base-url 明示・5同時・10秒以内のみ）",
    )
    parser.add_argument("--slo-p95-ms", type=float, default=DEFAULT_SLO_P95_MS)
    parser.add_argument("--slo-error-rate", type=float, default=DEFAULT_SLO_ERROR_RATE)
    parser.add_argument("--json-out", default=None, help="JSON 出力先")
    parser.add_argument("--md-out", default=None, help="Markdown 出力先")
    args = parser.parse_args(argv)

    base_url_explicit = args.base_url is not None
    base_url = args.base_url or DEFAULT_BASE_URL
    paths = _parse_paths(args.paths)

    errors = validate_target(
        base_url,
        concurrency=args.concurrency,
        duration=args.duration,
        allow_production=args.allow_production,
        base_url_explicit=base_url_explicit,
    )
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 2

    result = run_load(
        base_url,
        paths,
        concurrency=args.concurrency,
        duration=args.duration,
        timeout=args.timeout,
        warmup=args.warmup,
    )
    slo = evaluate_slo(
        result,
        p95_limit_ms=args.slo_p95_ms,
        error_rate_limit=args.slo_error_rate,
    )
    result["slo"] = slo
    markdown = build_markdown(result, slo)

    if args.json_out:
        path = Path(args.json_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.md_out:
        path = Path(args.md_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8")

    print(markdown)
    return 0 if slo["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
