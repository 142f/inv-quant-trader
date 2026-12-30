"""v0.1 主干策略对照回测：BTC 三组 A/B、ETH 过拟合验证、XAU 跨市场盲测。

用法（仓库根目录）：
    py -3.10 scripts/v0.1_对照回测.py

口径：
- 成本与研究脚本 `策略研究.costs` 完全一致（手续费/滑点/点差/资金费率）。
- 初始权益 5000，风险参数与 `交易运行` 默认 StrategySettings 一致。
- BTC/ETH 使用研究目录中 CURATED D1 数据；XAUUSD_DUKAS 长历史与独立来源 XAUUSDC
  仅带 LEGACY_ONLY 标记，按探索性口径显式放行并在结果中披露，不改写任何数据。
- 结果写入 `reports/v0.1对照回测/对照回测结果.json`，不覆盖既有封存验收结果。
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from inv.backtest.engine import BacktestEngine  # noqa: E402
from inv.backtest.statistics import evaluate_significance  # noqa: E402
from inv.domain.models import Bar  # noqa: E402
from inv.domain.settings import StrategySettings  # noqa: E402
from inv.paths import default_history_dir  # noqa: E402
from inv.strategy.factory import build_strategy, strategy_features, trading_settings  # noqa: E402
from inv.交易会话 import TradingSession  # noqa: E402
from inv.历史行情 import load_history  # noqa: E402
from 策略研究 import costs, implementation_hash, public_spec, summary  # noqa: E402

OUTPUT = ROOT / "reports" / "v0.1对照回测"
# 标准口径与研究脚本一致（5000）；放大口径用于消除最小手数（0.01 手）对高价 BTC/XAU 的约束。
EQUITY_PROFILES = {"standard_5000": 5000.0, "scaled_100000": 100000.0}

# BTC 三组 A/B 对照：A 突破默认固定止盈 2.0；B 突破关闭固定止盈；C 海龟 20/10 与 55/20。
CONFIGS = [
    dict(key="breakout_tp2", label="breakout 默认固定止盈 2.0", family="breakout",
         params={}, settings_overrides={}),
    dict(key="breakout_no_tp", label="breakout 关闭固定止盈", family="breakout",
         params={}, settings_overrides={"breakout_take_profit_mult": None}),
    dict(key="turtle_20_10", label="turtle 20/10 反向通道+ATR 吊灯止损", family="turtle",
         params={"entry_n": 20, "exit_n": 10, "stop_atr": 2.0}, settings_overrides={}),
    dict(key="turtle_55_20", label="turtle 55/20 反向通道+ATR 吊灯止损", family="turtle",
         params={"entry_n": 55, "exit_n": 20, "stop_atr": 2.0}, settings_overrides={}),
]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_alias_bars(root: Path, symbol: str, timeframe: str):
    """按研究目录只读加载指定来源的 K 线（用于独立来源 XAUUSDC 盲测）。"""
    import pandas as pd  # noqa: F401
    import pyarrow.parquet as parquet

    root = Path(root)
    databases = [p for p in (root / "metadata").glob("*.sqlite3") if p.name == "研究目录_v3.sqlite3"]
    if len(databases) != 1:
        raise ValueError("研究目录索引不唯一或不存在")
    connection = sqlite3.connect(databases[0].as_uri() + "?mode=ro", uri=True)
    try:
        row = connection.execute(
            """SELECT h.symbol,h.timeframe,o.path,o.stored_sha256,v.version
               FROM dataset_heads h JOIN dataset_versions v ON v.version=h.version
               JOIN data_aliases a ON a.logical_path=v.artifact_path
               JOIN data_objects o ON o.object_id=a.object_id
               WHERE h.symbol=? AND h.timeframe=?""",
            (symbol, timeframe),
        ).fetchone()
    finally:
        connection.close()
    if not row:
        raise ValueError(f"研究目录缺少 {symbol}/{timeframe}")
    source, tf, relative, expected_hash, version = row
    full = (root / relative).resolve()
    if not full.is_relative_to((root / "processed").resolve()):
        raise ValueError("行情索引路径越界")
    digest = _sha256(full)
    if digest != expected_hash:
        raise ValueError(f"{symbol}/{tf} 历史行情内容哈希不匹配")
    frame = parquet.read_table(full).to_pandas().sort_values("timestamp")
    frame = frame[frame.is_complete]
    if frame.timestamp.duplicated().any():
        raise ValueError("历史行情时间戳重复")
    bars = [
        Bar(item.timestamp.timestamp(), item.open, item.high, item.low, item.close,
            spread=max(0.0, float(getattr(item, "spread", 0) or 0)),
            volume=float(item.volume or 0))
        for item in frame.itertuples()
    ]
    meta = dict(
        source=source, timeframe=tf, path=str(full), sha256=digest, version=version,
        rows=len(bars),
        quality_status=sorted(frame.quality_status.unique().tolist()) if "quality_status" in frame.columns else [],
        quality_flags=sorted(frame.quality_flags.fillna("").unique().tolist()) if "quality_flags" in frame.columns else [],
        source_basis=sorted(frame.price_basis.unique().tolist()) if "price_basis" in frame.columns else [],
        quality_gate="exploratory_override",
        curated=False,
        quality_blockers=["独立来源仅带 LEGACY_ONLY 标记，按探索性盲测披露，不作为正式验收依据"],
    )
    return bars, meta


def run_case(asset: str, config: dict, bars: list[Bar], start: int = 0, end: int | None = None,
             initial_equity: float = 5000.0):
    """与策略研究 run_case 同口径运行一个配置；返回回测结果。"""
    end = len(bars) if end is None else end
    warm_start = max(0, start - 200)
    segment = bars[warm_start:end]
    family = config["family"]
    params = dict(config.get("params") or {})
    overrides = dict(config.get("settings_overrides") or {})
    settings: StrategySettings = trading_settings(family, asset, 42, {**params, "lookback_period": 20})
    if overrides:
        from dataclasses import replace
        settings = replace(settings, **overrides)
    features = strategy_features(family, segment, params)
    strategy = build_strategy(family, asset, features=features, params=params)
    engine = BacktestEngine(initial_equity=initial_equity, **costs(asset))
    session = TradingSession(engine, strategy, settings, public_spec(asset), warmup=start - warm_start)
    for bar in segment:
        session.on_bar(bar)
    return session.result()


def _curve_from_result(result: dict, initial_equity: float) -> list[dict]:
    """把 diagnostics.daily_equity（日序号 -> 权益）转成绘图折线并降采样到 600 点内。"""
    daily = result.diagnostics.get("daily_equity", {})
    if isinstance(daily, dict):
        curve = [{"t": int(day) * 86400, "v": float(value)} for day, value in sorted(daily.items())]
    else:
        curve = []
    step = max(1, len(curve) // 600)
    sampled = curve[::step]
    if curve and (not sampled or sampled[-1]["t"] != curve[-1]["t"]):
        sampled.append(curve[-1])
    return sampled


def _normalize_metrics(metrics: dict, initial_equity: float) -> dict:
    """按实际初始资金校正总收益率与恢复因子（研究脚本 summary 固定按 5000 计算）。"""
    final_equity = float(metrics.get("final_equity", initial_equity))
    total_return = final_equity / initial_equity - 1.0
    metrics["total_return"] = total_return
    metrics["recovery_factor"] = total_return / max(float(metrics.get("max_drawdown", 0.0)), 1e-12)
    metrics["average_holding_hours"] = float(metrics.get("average_holding_seconds", 0.0) or 0.0) / 3600.0
    return metrics


def _evaluate_profile(asset: str, config: dict, bars: list[Bar], initial_equity: float) -> dict:
    full = run_case(asset, config, bars, initial_equity=initial_equity)
    full_metrics = _normalize_metrics(summary(full), initial_equity)
    split = int(len(bars) * 0.7)
    is_metrics = _normalize_metrics(
        summary(run_case(asset, config, bars, 0, split, initial_equity=initial_equity)), initial_equity)
    oos_result = run_case(asset, config, bars, split, len(bars), initial_equity=initial_equity)
    oos_metrics = _normalize_metrics(summary(oos_result), initial_equity)
    trades = full.trades
    pnls = [t.net_pnl for t in trades]
    significance = evaluate_significance(
        pnls if len(pnls) >= 2 else list(full.equity_curve), trials=len(CONFIGS) * 4, seed=42)
    return dict(
        initial_equity=initial_equity,
        metrics=full_metrics,
        in_sample=is_metrics,
        out_of_sample=oos_metrics,
        significance=significance,
        equity_curve=_curve_from_result(full, initial_equity),
        trades=[dict(entry_time=t.entry_time, exit_time=t.exit_time, side=t.side,
                     entry_price=t.entry_price, exit_price=t.exit_price,
                     volume=t.volume, net_pnl=t.net_pnl, reason=getattr(t, "reason", None))
                for t in trades],
    )


def evaluate(asset: str, config: dict, bars: list[Bar]) -> dict:
    """全区间、IS（前 70%）、OOS（后 30%）三段指标与显著性（两个资金口径）。"""
    profiles = {name: _evaluate_profile(asset, config, bars, equity)
                for name, equity in EQUITY_PROFILES.items()}
    return dict(
        asset=asset,
        key=config["key"],
        label=config["label"],
        family=config["family"],
        params=config["params"],
        settings_overrides={k: (None if v is None else v) for k, v in (config.get("settings_overrides") or {}).items()},
        **profiles,
    )


def main():
    root = default_history_dir()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    # 严格门禁会因 XAU/H4 历史数据被拒；此处逐数据集判定，BTC/ETH D1 为 CURATED、XAU 为显式披露的探索性放行。
    history = load_history(root, require_curated=False)
    btc_bars, btc_meta = history[("BTC", "D1")]
    eth_bars, eth_meta = history[("ETH", "D1")]
    xau_long_bars, xau_long_meta = history[("XAU", "D1")]
    xau_ind_bars, xau_ind_meta = load_alias_bars(root, "XAUUSDC", "D1")
    for asset, meta in (("BTC", btc_meta), ("ETH", eth_meta)):
        if not meta.get("curated"):
            raise ValueError(f"{asset}/D1 未通过 CURATED 门禁，停止回测")

    datasets = {
        "BTC_D1": dict(source=btc_meta["source"], rows=len(btc_bars), start=_iso(btc_bars[0].timestamp),
                       end=_iso(btc_bars[-1].timestamp), quality_status=btc_meta["quality_status"],
                       quality_flags=btc_meta["quality_flags"], quality_gate=btc_meta["quality_gate"],
                       sha256=btc_meta["sha256"]),
        "ETH_D1": dict(source=eth_meta["source"], rows=len(eth_bars), start=_iso(eth_bars[0].timestamp),
                       end=_iso(eth_bars[-1].timestamp), quality_status=eth_meta["quality_status"],
                       quality_flags=eth_meta["quality_flags"], quality_gate=eth_meta["quality_gate"],
                       sha256=eth_meta["sha256"]),
        "XAU_DUKAS_D1": dict(source=xau_long_meta["source"], rows=len(xau_long_bars),
                             start=_iso(xau_long_bars[0].timestamp), end=_iso(xau_long_bars[-1].timestamp),
                             quality_status=xau_long_meta["quality_status"],
                             quality_flags=xau_long_meta["quality_flags"],
                             quality_gate="exploratory_override", sha256=xau_long_meta["sha256"]),
        "XAUUSDC_D1": dict(source=xau_ind_meta["source"], rows=len(xau_ind_bars),
                           start=_iso(xau_ind_bars[0].timestamp), end=_iso(xau_ind_bars[-1].timestamp),
                           quality_status=xau_ind_meta["quality_status"],
                           quality_flags=xau_ind_meta["quality_flags"],
                           quality_gate="exploratory_override", sha256=xau_ind_meta["sha256"]),
    }

    results = {"BTC": [], "ETH": [], "XAU_DUKAS": [], "XAUUSDC": []}

    def _log(bucket: str, key: str, entry: dict):
        m = entry["scaled_100000"]["metrics"]
        s = entry["standard_5000"]["metrics"]
        print(f"[{bucket}] {key}: scaled ret={m.get('total_return'):.3f} dd={m.get('max_drawdown'):.3f} "
              f"trades={m.get('trade_count')} sharpe={m.get('sharpe_ratio'):.2f} | "
              f"5000 ret={s.get('total_return'):.3f} trades={s.get('trade_count')}", flush=True)

    for asset, bars, bucket in (("BTC", btc_bars, "BTC"), ("ETH", eth_bars, "ETH")):
        for config in CONFIGS:
            entry = evaluate(asset, config, bars)
            results[bucket].append(entry)
            _log(bucket, config["key"], entry)
    for bars, bucket in ((xau_long_bars, "XAU_DUKAS"), (xau_ind_bars, "XAUUSDC")):
        for config in CONFIGS:
            entry = evaluate("XAU", config, bars)
            results[bucket].append(entry)
            _log(bucket, config["key"], entry)

    # ETH 过拟合检查：对候选 breakout_no_tp 在 BTC/ETH 同时做 3×3 参数邻域扰动（放大资金口径）。
    sensitivity = {}
    for asset, bars in (("BTC", btc_bars), ("ETH", eth_bars)):
        rows = []
        for lookback in (15, 20, 25):
            for atr_mult in (1.5, 2.0, 2.5):
                cfg = dict(key="breakout_no_tp_sens", label="邻域", family="breakout",
                           params={"breakout_lookback": lookback, "breakout_atr_mult": atr_mult},
                           settings_overrides={"breakout_take_profit_mult": None})
                result = _normalize_metrics(
                    summary(run_case(asset, cfg, bars, initial_equity=EQUITY_PROFILES["scaled_100000"])),
                    EQUITY_PROFILES["scaled_100000"])
                rows.append(dict(lookback=lookback, atr_mult=atr_mult,
                                 total_return=result["total_return"], max_drawdown=result["max_drawdown"],
                                 sharpe_ratio=result["sharpe_ratio"], calmar_ratio=result["calmar_ratio"],
                                 profit_factor=result["profit_factor"], trade_count=result["trade_count"]))
        sensitivity[asset] = rows
        positive = sum(1 for row in rows if row["total_return"] > 0)
        print(f"[{asset}] breakout_no_tp 邻域 9 组：正收益 {positive}/9，收益区间 "
              f"{min(r['total_return'] for r in rows)*100:.1f}%~{max(r['total_return'] for r in rows)*100:.1f}%", flush=True)

    payload = dict(
        generated_at=datetime.now(timezone.utc).isoformat(),
        implementation_hash=implementation_hash(),
        initial_equity_profiles=EQUITY_PROFILES,
        cost_assumptions={a: costs(a) for a in ("BTC", "ETH", "XAU")},
        datasets=datasets,
        configs=[{k: v for k, v in c.items()} for c in CONFIGS],
        results=results,
        sensitivity=sensitivity,
        notes=[
            "BTC/ETH D1 使用研究目录 CURATED 数据；XAU 两个来源均为 LEGACY_ONLY，按探索性口径披露。",
            "XAUUSDC 为独立来源（2018-06-28 起），XAUUSD_DUKAS 为长历史来源（2005-01-02 起）。",
            "所有配置使用同一成本口径；IS/OOS 按 70%/30% 切分。",
            "standard_5000 与研究脚本一致；scaled_100000 用于消除 0.01 最小手数对高价 BTC/XAU 的约束，"
            "使全区间与 OOS 交易样本可比。",
        ],
    )
    (OUTPUT / "对照回测结果.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("saved", OUTPUT / "对照回测结果.json")


if __name__ == "__main__":
    main()
