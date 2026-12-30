"""唐奇安通道突破（海龟 20/10 与 55/20 增强版）多品种研究脚本（V2）。

研究脚本直接复用 ``inv.strategy.turtle`` 中与交易引擎相同的实现，不另存一份策略代码。
仅在开发段对比 4 类策略变体：
  1. ``baseline_breakout``     原版 AdaptiveStrategy('breakout')（基线）
  2. ``donchian_20_10``        海龟系统 1 原型（20 根突破入场 / 10 根反向通道离场）
  3. ``donchian_20_10_trend``  增强版（20/10 + 慢速 EMA 趋势过滤 + 极端高波过滤）
  4. ``donchian_55_20``        海龟系统 2 长周期（55 根入场 / 20 根离场，降低换手成本）

并补充开发段 3 折滚动 Walk-Forward 中位 Calmar 与 1x/2x/3x 成本压力对照，
支持通过 ``--symbols`` / ``--timeframe`` 自动扩展更多品种与周期。

典型用法（仓库根目录）：
    python scripts/唐奇安增强研究.py
    python scripts/唐奇安增强研究.py --symbols BTC,ETH,XAU,SOL,XAG,EURUSD --timeframe D1
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from statistics import median
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from inv.backtest.engine import BacktestEngine
from inv.domain.models import SymbolSpec
from inv.domain.settings import StrategySettings
from inv.paths import default_history_dir
from inv.strategy.base import BaseStrategy
from inv.strategy.turtle import DonchianTurtleStrategy, donchian_features
from archive.inv.strategy.行情自适应 import AdaptiveStrategy, causal_features
from inv.交易会话 import TradingSession
from inv.仓位风控 import RiskPolicy
from 策略研究 import OUTPUT, aligned_history, costs, public_spec, save, summary


def _safe_spec(asset: str) -> SymbolSpec:
    """复用公开合约规格，对扩展品种给出保守默认规格。"""
    try:
        return public_spec(asset)
    except Exception:
        return SymbolSpec(symbol=asset, price_tick=0.01, volume_min=0.01, volume_max=100.0, volume_step=0.01)


def _scaled_costs(asset: str, multiplier: float = 1.0) -> dict[str, float]:
    """复用公开成本参数并按倍率缩放，用于 1x/2x/3x 成本压力对照。"""
    try:
        base = dict(costs(asset))
    except Exception:
        base = {
            "commission_pct": 0.0006,
            "slippage_pct": 0.0004,
            "spread_pct": 0.0003,
            "funding_daily": 0.0001,
        }
    return {k: float(v) * multiplier for k, v in base.items()}


def run_single(
    asset: str,
    bars: list[Any],
    strategy: BaseStrategy,
    *,
    cost_cfg: dict[str, float],
    stop_atr: float = 2.0,
    warmup: int = 100,
) -> dict[str, Any]:
    """在统一风控与严格因果引擎下运行单段回测。"""
    settings = StrategySettings(asset, 42, entry_threshold=1.5, stop_loss_atr=stop_atr, take_profit_atr=stop_atr * 2)
    session = TradingSession(
        BacktestEngine(**cost_cfg, risk_policy=RiskPolicy()),
        strategy,
        settings,
        _safe_spec(asset),
        warmup=warmup,
    )
    for bar in bars:
        session.on_bar(bar)
    return summary(session.result())


def walk_forward_median_calmar(
    asset: str,
    bars: list[Any],
    feat: list[dict[str, float]],
    builder,
    *,
    cost_cfg: dict[str, float],
    folds: int = 3,
) -> float:
    """在开发段后半程做滚动分段验证，返回各折 Calmar 中位数。"""
    n = len(bars)
    scores: list[float] = []
    for j in range(folds):
        start = int(n * (0.5 + j * (0.5 / folds)))
        end = int(n * (0.5 + (j + 1) * (0.5 / folds)))
        warm = max(0, start - 180)
        if end - start < 40:
            continue
        m = run_single(
            asset,
            bars[warm:end],
            builder(feat[warm:end]),
            cost_cfg=cost_cfg,
            warmup=start - warm,
        )
        scores.append(float(m.get("calmar_ratio", 0.0)))
    return float(median(scores)) if scores else 0.0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", default=default_history_dir(), help="历史行情目录")
    parser.add_argument("--lock", default="第二轮研究.json", help="用于读取开发段 seal_index 的锁定文件")
    parser.add_argument("--symbols", default="", help="逗号分隔品种列表；留空则自动扫描目录内全部可用开发段品种")
    parser.add_argument("--timeframe", default="D1", help="周期（默认 D1，海龟持有期数周-数月）")
    args = parser.parse_args()

    history = aligned_history(args.history)
    lock_path = OUTPUT / args.lock
    lock_data = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.is_file() else {}
    datasets = lock_data.get("datasets", {})

    wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()} if args.symbols else None
    results: list[dict[str, Any]] = []

    for (asset, tf), (bars, _meta) in sorted(history.items()):
        if tf != args.timeframe:
            continue
        if wanted and asset.upper() not in wanted:
            continue
        seal = datasets.get(f"{asset}/{tf}", {}).get("seal_index", int(len(bars) * 0.8))
        dev_bars = bars[:seal]
        if len(dev_bars) < 220:
            continue

        base_feat = causal_features(dev_bars)
        f20_10 = donchian_features(dev_bars, entry_n=20, exit_n=10, atr_n=20, slow_ema_n=100)
        f55_20 = donchian_features(dev_bars, entry_n=55, exit_n=20, atr_n=20, slow_ema_n=100)
        c1, c2, c3 = _scaled_costs(asset, 1.0), _scaled_costs(asset, 2.0), _scaled_costs(asset, 3.0)

        variants = [
            ("baseline_breakout", base_feat, lambda f: AdaptiveStrategy("breakout", asset, "breakout", features=f, params={"trend_adx": 20})),
            ("donchian_20_10", f20_10, lambda f: DonchianTurtleStrategy("donchian_20_10", asset, entry_n=20, exit_n=10, stop_atr=2.0, features=f)),
            ("donchian_20_10_trend", f20_10, lambda f: DonchianTurtleStrategy("donchian_20_10_trend", asset, entry_n=20, exit_n=10, stop_atr=2.5, use_trend_filter=True, max_atr_rank=0.98, features=f)),
            ("donchian_55_20", f55_20, lambda f: DonchianTurtleStrategy("donchian_55_20", asset, entry_n=55, exit_n=20, stop_atr=2.5, use_trend_filter=True, max_atr_rank=0.98, features=f)),
        ]

        row: dict[str, Any] = {"asset": asset, "timeframe": tf, "dev_bars": len(dev_bars), "variants": {}}
        for name, feat, builder in variants:
            m1 = run_single(asset, dev_bars, builder(feat), cost_cfg=c1)
            m2 = run_single(asset, dev_bars, builder(feat), cost_cfg=c2)
            m3 = run_single(asset, dev_bars, builder(feat), cost_cfg=c3)
            wf_calmar = walk_forward_median_calmar(asset, dev_bars, feat, builder, cost_cfg=c1)
            row["variants"][name] = {
                "cost_1x": m1,
                "cost_2x_sharpe": m2.get("sharpe_ratio", 0.0),
                "cost_3x_sharpe": m3.get("sharpe_ratio", 0.0),
                "wf_median_calmar": wf_calmar,
            }

        base_m = row["variants"]["baseline_breakout"]["cost_1x"]
        row["regression_gate"] = evaluate_regression_gate(base_m, row["variants"])
        row["delta_sharpe_vs_baseline"] = {
            k: round(float(v["cost_1x"].get("sharpe_ratio", 0.0)) - float(base_m.get("sharpe_ratio", 0.0)), 4)
            for k, v in row["variants"].items()
            if k != "baseline_breakout"
        }
        results.append(row)

    passed_pairs = [
        f"{r['asset']}:{name}"
        for r in results
        for name, gate in r.get("regression_gate", {}).items()
        if gate.get("passed")
    ]
    overall_pass = bool(results) and len(passed_pairs) > 0
    payload = {
        "development_only": True,
        "timeframe": args.timeframe,
        "variants": ["baseline_breakout", "donchian_20_10", "donchian_20_10_trend", "donchian_55_20"],
        "strict_gate_rule": "max_drawdown<=baseline 且 sharpe_ratio>=baseline 且 net_profit>=baseline 且 calmar_ratio>=baseline（任一更差即不通过）",
        "overall_gate_passed": overall_pass,
        "passed_variants": passed_pairs,
        "results": results,
    }
    save("唐奇安增强研究.json", payload)
    print(
        json.dumps(
            {
                "evaluated_symbols": len(results),
                "overall_gate_passed": overall_pass,
                "verdict": "PASS（存在无回退且更优或持平的变体）" if overall_pass else "FAIL（存在回撤或核心指标更差，本次修改不通过）",
                "passed_variants": passed_pairs,
                "output": str(OUTPUT / "唐奇安增强研究.json"),
            },
            ensure_ascii=False,
        )
    )
    if not overall_pass:
        raise SystemExit(1)


def evaluate_regression_gate(
    baseline: dict[str, Any],
    variants: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """严格对比修改前后核心指标：任一指标变差即判定本次修改不通过。"""
    gate: dict[str, dict[str, Any]] = {}
    base_dd = float(baseline.get("max_drawdown", 0.0))
    base_sh = float(baseline.get("sharpe_ratio", 0.0))
    base_pnl = float(baseline.get("net_profit", 0.0))
    base_calmar = float(baseline.get("calmar_ratio", 0.0))

    for name, item in variants.items():
        if name == "baseline_breakout":
            continue
        m = item["cost_1x"]
        dd = float(m.get("max_drawdown", 0.0))
        sh = float(m.get("sharpe_ratio", 0.0))
        pnl = float(m.get("net_profit", 0.0))
        calmar = float(m.get("calmar_ratio", 0.0))

        regressed: list[str] = []
        if dd > base_dd + 1e-12:
            regressed.append(f"最大回撤恶化 ({base_dd:.4%} -> {dd:.4%})")
        if sh < base_sh - 1e-12:
            regressed.append(f"夏普下降 ({base_sh:.4f} -> {sh:.4f})")
        if pnl < base_pnl - 1e-12:
            regressed.append(f"净利下降 ({base_pnl:.2f} -> {pnl:.2f})")
        if calmar < base_calmar - 1e-12:
            regressed.append(f"Calmar下降 ({base_calmar:.4f} -> {calmar:.4f})")

        gate[name] = {
            "passed": len(regressed) == 0,
            "verdict": "PASS" if len(regressed) == 0 else "FAIL（本次修改不通过）",
            "deltas": {
                "max_drawdown": round(dd - base_dd, 6),
                "sharpe_ratio": round(sh - base_sh, 4),
                "net_profit": round(pnl - base_pnl, 2),
                "calmar_ratio": round(calmar - base_calmar, 4),
            },
            "regressed_metrics": regressed,
        }
    return gate


if __name__ == "__main__":
    main()
