"""交易运行指标：线程安全追加 JSONL，并提供离线聚合。

默认写入 ``运行状态/指标``，不读写 logs/ 或 data/。测试可通过 directory 注入 tmp_path。
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from inv.paths import project_root

DEFAULT_METRICS_DIR = project_root() / "运行状态" / "指标"
METRICS_PREFIX = "交易指标_"
EQUITY_FILE = "权益曲线.jsonl"


class MetricsRecorder:
    def __init__(self, directory: str | Path | None = None, *,
                 clock: Callable[[], float] = time.time):
        self.directory = Path(directory) if directory is not None else DEFAULT_METRICS_DIR
        self._clock = clock
        self._lock = threading.RLock()

    def _date(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d")

    def _metrics_path(self, ts: float) -> Path:
        return self.directory / f"{METRICS_PREFIX}{self._date(ts)}.jsonl"

    def _append(self, path: Path, event: dict[str, Any]) -> bool:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
            return True
        except OSError:
            return False

    def record(self, event_type: str, *, timestamp: float | None = None,
               symbol: str | None = None, strategy: str | None = None,
               expected_price: float | None = None, fill_price: float | None = None,
               slippage: float | None = None, latency_ms: float | None = None,
               requested_volume: float | None = None, filled_volume: float | None = None,
               remaining_volume: float | None = None, reject_reason: str | None = None,
               equity: float | None = None, margin: float | None = None,
               margin_level: float | None = None, **extra: Any) -> dict[str, Any]:
        """追加一条指标事件；数值字段非有限值时置空，避免 JSON allow_nan 失败。"""
        ts = float(timestamp if timestamp is not None else self._clock())

        def finite(value: Any) -> float | None:
            if value is None:
                return None
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            return number if math.isfinite(number) else None

        event: dict[str, Any] = {
            "ts": ts,
            "time": datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S%z"),
            "event": str(event_type or "unknown"),
            "symbol": symbol,
            "strategy": strategy,
            "expected_price": finite(expected_price),
            "fill_price": finite(fill_price),
            "slippage": finite(slippage),
            "latency_ms": finite(latency_ms),
            "requested_volume": finite(requested_volume),
            "filled_volume": finite(filled_volume),
            "remaining_volume": finite(remaining_volume),
            "reject_reason": reject_reason,
            "equity": finite(equity),
            "margin": finite(margin),
            "margin_level": finite(margin_level),
        }
        for key, value in extra.items():
            if key in event:
                continue
            if isinstance(value, (int, float, str, bool)) or value is None:
                event[key] = value
            else:
                event[key] = str(value)

        with self._lock:
            self._append(self._metrics_path(ts), event)
            if event["equity"] is not None:
                self._append(self.directory / EQUITY_FILE, {
                    "ts": ts,
                    "time": event["time"],
                    "symbol": symbol,
                    "strategy": strategy,
                    "equity": event["equity"],
                    "margin": event["margin"],
                    "margin_level": event["margin_level"],
                })
        return event

    def record_equity(self, equity: float, *, margin: float | None = None,
                     margin_level: float | None = None, symbol: str | None = None,
                     strategy: str | None = None, timestamp: float | None = None) -> dict[str, Any]:
        return self.record("权益", timestamp=timestamp, symbol=symbol, strategy=strategy,
                           equity=equity, margin=margin, margin_level=margin_level)

    def record_order_result(self, event_type: str, *, symbol: str | None = None,
                            strategy: str | None = None, expected_price: float | None = None,
                            fill_price: float | None = None, slippage: float | None = None,
                            latency_ms: float | None = None, requested_volume: float | None = None,
                            filled_volume: float | None = None, remaining_volume: float | None = None,
                            reject_reason: str | None = None, equity: float | None = None,
                            margin: float | None = None, margin_level: float | None = None,
                            timestamp: float | None = None) -> dict[str, Any]:
        return self.record(
            event_type, timestamp=timestamp, symbol=symbol, strategy=strategy,
            expected_price=expected_price, fill_price=fill_price, slippage=slippage,
            latency_ms=latency_ms, requested_volume=requested_volume,
            filled_volume=filled_volume, remaining_volume=remaining_volume,
            reject_reason=reject_reason, equity=equity, margin=margin,
            margin_level=margin_level,
        )


def _iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), math.ceil(percentile * len(ordered))))
    return ordered[rank - 1]


def summarize_metrics(directory: str | Path | None = None) -> dict[str, Any]:
    """聚合指标目录；损坏行跳过，目录不存在时返回零值摘要。"""
    metrics_dir = Path(directory) if directory is not None else DEFAULT_METRICS_DIR
    rows: list[dict[str, Any]] = []
    if metrics_dir.is_dir():
        for path in sorted(metrics_dir.glob(f"{METRICS_PREFIX}*.jsonl")):
            rows.extend(_iter_jsonl(path))

    fills = [row for row in rows if row.get("event") in ("成交", "部分成交", "partial", "accepted")]
    rejects = [row for row in rows if row.get("event") in ("拒单", "rejected")]
    slippages = [abs(float(row["slippage"])) for row in fills
                 if isinstance(row.get("slippage"), (int, float)) and math.isfinite(float(row["slippage"]))]
    latencies = [float(row["latency_ms"]) for row in rows
                 if isinstance(row.get("latency_ms"), (int, float)) and math.isfinite(float(row["latency_ms"]))]

    equity_rows: list[dict[str, Any]] = []
    equity_path = metrics_dir / EQUITY_FILE
    if equity_path.is_file():
        equity_rows.extend(_iter_jsonl(equity_path))
    if not equity_rows:
        equity_rows = [row for row in rows if row.get("equity") is not None]

    latest_equity = None
    latest_margin_level = None
    if equity_rows:
        latest = max(equity_rows, key=lambda row: float(row.get("ts", 0) or 0))
        latest_equity = latest.get("equity")
        latest_margin_level = latest.get("margin_level")

    order_count = len(fills) + len(rejects)
    return {
        "directory": str(metrics_dir),
        "events": len(rows),
        "fills": len(fills),
        "rejects": len(rejects),
        "reject_rate": (len(rejects) / order_count) if order_count else 0.0,
        "avg_slippage": sum(slippages) / len(slippages) if slippages else None,
        "p95_latency_ms": _percentile(latencies, 0.95),
        "latest_equity": latest_equity,
        "latest_margin_level": latest_margin_level,
    }
