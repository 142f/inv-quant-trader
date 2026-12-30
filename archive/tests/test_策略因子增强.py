"""W2 策略因子增强、行情迟滞、出场机制与网格生命周期测试。

全部使用合成数据与 tmp_path，不读取任何项目禁读目录；不依赖外网。
运行：py -3.10 -m pytest tests/test_策略因子增强.py -q
"""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from inv.backtest.engine import BacktestEngine
from inv.domain.models import Bar, Signal, SignalType, SymbolSpec
from inv.domain.settings import StrategySettings
from inv.strategy.base import BaseStrategy
from archive.inv.strategy.行情自适应 import AdaptiveStrategy, causal_features
from archive.inv.strategy.grid_planner import (
    apply_inventory_cap,
    build_grid_book,
    counter_trend_blocked,
    dynamic_grid_spacing,
    inventory_pressure,
    reconcile_target_book,
    spacing_multiplier,
    trend_layer_cap,
)
from inv.交易会话 import TradingSession
from inv.因子数据 import (
    ALL_FACTOR_COLUMNS,
    attach_factors,
    factor_coverage,
    load_factor_table,
    schema_for,
)


# ---------------------------------------------------------------------------
# 公共构造工具
# ---------------------------------------------------------------------------

def make_bars(n=120, start=0.0, step=86400.0, price=100.0,
              drift=0.0, volume=100.0, spread=0.0):
    """生成 OHLC 合法的合成 K 线；drift>0 为单调上行。"""
    bars = []
    for i in range(n):
        close = price + drift * i
        bars.append(Bar(
            start + i * step,
            close, close + 1.0, close - 1.0, close,
            spread=spread, volume=volume + i,
        ))
    return bars


class ScriptedStrategy(BaseStrategy):
    """按 index 返回预置信号的测试策略。"""

    def __init__(self, signals):
        super().__init__("test", "TEST")
        self.signals = signals or {}

    def compute_signals(self, bars, current_index, settings):
        return [
            Signal(self._get_timestamp(bars, current_index), self.symbol, **s)
            for s in self.signals.get(current_index, [])
        ]


def make_session(settings, bars, signals=None, engine_kwargs=None):
    engine = BacktestEngine(
        initial_equity=100_000.0, commission_pct=0.0, slippage_pct=0.0,
        spread_pct=0.0, **(engine_kwargs or {}),
    )
    strategy = ScriptedStrategy(signals)
    spec = SymbolSpec(
        "TEST", 0.01, 0.01, 10000.0, 0.01,
        contract_size=1, tick_size=0.01, tick_value=0.01,
    )
    session = TradingSession(engine, strategy, settings, spec)
    return session, engine, strategy


def flat_bars_with_entry(entry_index=19, n=26, high=101.0, low=99.0,
                         open_price=100.0, close_price=100.0,
                         override=None):
    """生成 ATR 稳定为 2 的横盘 K 线，可对指定根覆盖 OHLC。"""
    bars = []
    for i in range(n):
        o, h, l, c = open_price, high, low, close_price
        if override and i in override:
            o, h, l, c = override[i]
        bars.append(Bar(float(i * 86400), o, h, l, c, volume=100.0))
    return bars


# ---------------------------------------------------------------------------
# P0-1 因子加载、因果对齐与覆盖率
# ---------------------------------------------------------------------------

class FactorLoaderTests(unittest.TestCase):
    def test_missing_path_returns_empty_dict(self):
        self.assertEqual(load_factor_table("D:/__not_exist__/factor.csv"), {})
        self.assertEqual(load_factor_table(None), {})
        self.assertEqual(load_factor_table(""), {})

    def test_csv_loaded_with_time_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f.csv"
            with open(path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["timestamp", "dxy_return", "real_yield_change"])
                writer.writerow([100, "-0.01", "-0.02"])
                writer.writerow([200, "0.005", "0.001"])
            table = load_factor_table(path)
            self.assertEqual(set(table.keys()), {100.0, 200.0})
            self.assertAlmostEqual(table[100.0]["dxy_return"], -0.01)

    def test_strict_backward_alignment_no_future_leak(self):
        factors = {100.0: {"dxy_return": -0.01}, 200.0: {"dxy_return": 0.02}}
        bars = [Bar(float(t), 100, 101, 99, 100) for t in (0, 99, 100, 150, 200, 250)]
        aligned = attach_factors(bars, factors)
        # 早于首个因子：不可用、NaN。
        self.assertEqual(aligned[0]["factor_available"], 0)
        self.assertTrue(aligned[0]["dxy_return"] != aligned[0]["dxy_return"])  # NaN
        # 等于因子时间戳可用（<=）。
        self.assertEqual(aligned[2]["factor_available"], 1)
        self.assertAlmostEqual(aligned[2]["dxy_return"], -0.01)
        # 150 只能看到 100，不能提前看到 200 的值。
        self.assertAlmostEqual(aligned[3]["dxy_return"], -0.01)
        # 250 取最近的 200。
        self.assertAlmostEqual(aligned[5]["dxy_return"], 0.02)

    def test_missing_values_and_coverage(self):
        factors = {
            100.0: {"dxy_return": -0.01, "funding_rate": ""},
        }
        bars = [Bar(float(t), 100, 101, 99, 100) for t in (0, 100, 200)]
        aligned = attach_factors(bars, factors)
        self.assertEqual(aligned[0]["factor_available"], 0)
        self.assertEqual(aligned[1]["factor_available"], 1)
        # 空字符串解析为 NaN，而不是 0。
        self.assertTrue(aligned[1]["funding_rate"] != aligned[1]["funding_rate"])
        coverage = factor_coverage(bars, factors)
        self.assertEqual(coverage["bars"], 3)
        self.assertEqual(coverage["covered_bars"], 2)
        self.assertAlmostEqual(coverage["available_ratio"], 2 / 3)
        self.assertAlmostEqual(coverage["columns"]["dxy_return"], 2 / 3)
        self.assertIn("funding_rate", coverage["missing_columns"])

    def test_schema_known_columns(self):
        self.assertIn("dxy_return", schema_for("XAU"))
        self.assertIn("funding_rate", schema_for("BTC"))
        self.assertEqual(len(ALL_FACTOR_COLUMNS), 9)


# ---------------------------------------------------------------------------
# P0-1 价格衍生因子
# ---------------------------------------------------------------------------

class CausalFeatureTests(unittest.TestCase):
    def test_uptrend_rsi_ema_macd_volume(self):
        bars = make_bars(160, drift=0.2, volume=100)
        features = causal_features(bars)
        last = features[-1]
        self.assertGreater(last["rsi14"], 70)
        self.assertEqual(last["ema_trend"], 1)
        self.assertGreater(last["macd_hist"], 0)
        self.assertGreater(last["volume_confirm"], 0)
        self.assertGreater(last["donchian_width"], 0)
        self.assertGreater(last["realized_vol"], 0)

    def test_downtrend_ema_alignment(self):
        bars = make_bars(160, drift=-0.2, volume=100)
        last = causal_features(bars)[-1]
        self.assertEqual(last["ema_trend"], -1)
        self.assertLess(last["rsi14"], 30)
        self.assertLess(last["macd_hist"], 0)

    def test_future_bars_do_not_change_past_features(self):
        bars = make_bars(260, drift=0.05)
        original = causal_features(bars)
        changed = causal_features(
            bars[:200] + [
                Bar(b.timestamp, b.open, b.high * 1.5, b.low * 0.5, b.close * 2,
                    volume=b.volume)
                for b in bars[200:]
            ]
        )
        self.assertEqual(original[:200], changed[:200])

    def test_external_factors_merged_with_availability(self):
        bars = [Bar(float(i), 100, 101, 99, 100) for i in range(120)]
        table = {50.0: {"dxy_return": -0.01, "funding_rate": 0.001}}
        features = causal_features(bars, factors=table)
        self.assertEqual(features[40]["factor_available"], 0)
        self.assertEqual(features[40]["dxy_return"], 0.0)
        self.assertEqual(features[60]["factor_available"], 1)
        self.assertAlmostEqual(features[60]["dxy_return"], -0.01)
        self.assertAlmostEqual(features[60]["funding_rate"], 0.001)


# ---------------------------------------------------------------------------
# P0-1 因子/指标门控
# ---------------------------------------------------------------------------

class FactorGateTests(unittest.TestCase):
    def _strategy(self, **params):
        return AdaptiveStrategy(
            "a", "TEST", family="trend", params=params or {}
        )

    def test_macro_trend_gate(self):
        s = self._strategy(require_macro_trend=True)
        settings = StrategySettings("T", 1)
        # 美元/实际利率均未走弱：不允许顺势多。
        self.assertFalse(s._entry_allowed(1, {"dxy_return": 0.0,
                                              "real_yield_change": 0.0}, settings))
        # 美元走弱即可放行。
        self.assertTrue(s._entry_allowed(1, {"dxy_return": -0.01,
                                            "real_yield_change": 0.0}, settings))
        # 实际利率下行也可放行。
        self.assertTrue(s._entry_allowed(1, {"dxy_return": 0.0,
                                            "real_yield_change": -0.02}, settings))
        # 空头不受该多头门控限制。
        self.assertTrue(s._entry_allowed(-1, {"dxy_return": 0.0,
                                              "real_yield_change": 0.0}, settings))

    def test_funding_crowding_gate(self):
        s = self._strategy(funding_crowding=True)
        settings = StrategySettings("T", 1)
        self.assertFalse(s._entry_allowed(1, {"funding_rate": 0.001}, settings))
        self.assertTrue(s._entry_allowed(1, {"funding_rate": 0.0001}, settings))
        self.assertTrue(s._entry_allowed(-1, {"funding_rate": 0.001}, settings))

    def test_macd_volume_rsi_gates(self):
        settings = StrategySettings("T", 1)
        macd = self._strategy(use_macd_filter=True)
        self.assertFalse(macd._entry_allowed(1, {"macd_hist": -0.1}, settings))
        self.assertTrue(macd._entry_allowed(1, {"macd_hist": 0.1}, settings))
        self.assertFalse(macd._entry_allowed(-1, {"macd_hist": 0.1}, settings))

        vol = self._strategy(use_volume_confirm=True)
        self.assertFalse(vol._entry_allowed(1, {"volume_confirm": 0}, settings))
        self.assertTrue(vol._entry_allowed(1, {"volume_confirm": 1}, settings))

        rsi = self._strategy(use_rsi_filter=True)
        self.assertFalse(rsi._entry_allowed(1, {"rsi14": 75}, settings))
        self.assertTrue(rsi._entry_allowed(1, {"rsi14": 50}, settings))
        self.assertFalse(rsi._entry_allowed(-1, {"rsi14": 20}, settings))

    def test_gates_default_off(self):
        s = AdaptiveStrategy("a", "TEST", family="trend")
        settings = StrategySettings("T", 1)
        # 极端值在所有开关关闭时不拦截。
        self.assertTrue(s._entry_allowed(
            1, {"dxy_return": 1.0, "funding_rate": 1.0, "macd_hist": -1,
                "volume_confirm": 0, "rsi14": 99}, settings))

    def test_compute_signals_blocked_by_macro(self):
        bars = make_bars(120, drift=0.2)
        base = causal_features(bars)
        # 注入宏观因子：美元与实际利率均走强，多头应被过滤。
        for row in base:
            row["dxy_return"] = 0.01
            row["real_yield_change"] = 0.01
            row["factor_available"] = 1
        settings = StrategySettings("T", 1)
        blocked = AdaptiveStrategy(
            "a", "TEST", family="trend", features=base,
            params={"require_macro_trend": True},
        )
        signals = blocked.compute_signals(bars, 119, settings)
        self.assertTrue(all(s.signal_type == SignalType.HOLD for s in signals))

        allowed = AdaptiveStrategy(
            "a", "TEST", family="trend", features=base,
            params={"require_macro_trend": True},
        )
        allowed.factor_table = {0.0: {"dxy_return": -0.01}}
        # 直接把因子改为宽松值（模拟对齐结果）。
        for row in base:
            row["dxy_return"] = -0.01
        signals = allowed.compute_signals(bars, 119, settings)
        self.assertTrue(any(s.signal_type == SignalType.BUY for s in signals))


# ---------------------------------------------------------------------------
# P1-1 regime 确认/冷却 + 高周期过滤
# ---------------------------------------------------------------------------

class RegimeAndHtfTests(unittest.TestCase):
    def test_confirmation_requires_consecutive_bars(self):
        s = AdaptiveStrategy("a", "TEST", family="regime_adaptive")
        settings = StrategySettings("T", 1, regime_confirm_bars=2)
        self.assertEqual(s._confirm_regime("range", settings), "range")
        # 单根噪声不切换。
        self.assertEqual(s._confirm_regime("trend", settings), "range")
        self.assertEqual(s._confirm_regime("trend", settings), "trend")

    def test_cooldown_blocks_opposite_flip(self):
        s = AdaptiveStrategy("a", "TEST", family="regime_adaptive")
        settings = StrategySettings(
            "T", 1, regime_confirm_bars=1, regime_cooldown_bars=3
        )
        s._confirm_regime("range", settings)
        self.assertEqual(s._confirm_regime("trend", settings), "trend")
        # 冷却 3 根内即使出现相反 regime 也维持 trend。
        for _ in range(3):
            self.assertEqual(s._confirm_regime("range", settings), "trend")
        # 冷却结束后，连续确认 1 根即可切换。
        self.assertEqual(s._confirm_regime("range", settings), "range")

    def test_default_confirm_one_immediate(self):
        s = AdaptiveStrategy("a", "TEST", family="regime_adaptive")
        settings = StrategySettings("T", 1)
        for regime in ("range", "breakout", "strong_uptrend", "range"):
            self.assertEqual(s._confirm_regime(regime, settings), regime)

    def test_htf_filter(self):
        s = AdaptiveStrategy("a", "TEST", family="trend")
        on = StrategySettings("T", 1, higher_timeframe_filter=True)
        off = StrategySettings("T", 1)
        self.assertTrue(s._htf_allows(1, {"htf_trend": 1}, on))
        self.assertFalse(s._htf_allows(1, {"htf_trend": -1}, on))
        self.assertFalse(s._htf_allows(-1, {"htf_trend": 1}, on))
        self.assertTrue(s._htf_allows(-1, {"htf_trend": -1}, on))
        # 无高周期方向（0/缺失）时，开启过滤则不允许新开仓。
        self.assertFalse(s._htf_allows(1, {"htf_trend": 0}, on))
        self.assertFalse(s._htf_allows(1, {}, on))
        # 默认关闭：不拦截。
        self.assertTrue(s._htf_allows(1, {"htf_trend": -1}, off))


# ---------------------------------------------------------------------------
# 设置解析
# ---------------------------------------------------------------------------

class SettingsParsingTests(unittest.TestCase):
    def test_new_fields_default_and_legacy_parse(self):
        settings = StrategySettings("T", 1)
        self.assertEqual(settings.regime_confirm_bars, 1)
        self.assertEqual(settings.regime_cooldown_bars, 0)
        self.assertEqual(settings.max_holding_bars, 0)
        self.assertEqual(settings.partial_tp_fraction, 0.0)
        self.assertEqual(settings.partial_tp_atr, 0.0)
        self.assertEqual(settings.breakeven_atr, 0.0)
        self.assertFalse(settings.higher_timeframe_filter)

        raw = {
            "symbol": "T", "magic": 1,
            "regime_confirm_bars": 3, "regime_cooldown_bars": 2,
            "max_holding_bars": 10, "partial_tp_fraction": 0.5,
            "partial_tp_atr": 1.5, "breakeven_atr": 1.0,
            "higher_timeframe_filter": "true",
        }
        parsed = StrategySettings.from_legacy(raw)
        self.assertEqual(parsed.regime_confirm_bars, 3)
        self.assertEqual(parsed.regime_cooldown_bars, 2)
        self.assertEqual(parsed.max_holding_bars, 10)
        self.assertAlmostEqual(parsed.partial_tp_fraction, 0.5)
        self.assertAlmostEqual(parsed.partial_tp_atr, 1.5)
        self.assertAlmostEqual(parsed.breakeven_atr, 1.0)
        self.assertTrue(parsed.higher_timeframe_filter)
        # from_mapping 别名可用。
        self.assertEqual(StrategySettings.from_mapping(raw).max_holding_bars, 10)


# ---------------------------------------------------------------------------
# P1-2 出场机制
# ---------------------------------------------------------------------------

class ExitMechanismTests(unittest.TestCase):
    def _entry_signal(self):
        return {19: [dict(
            signal_type=SignalType.BUY, price=100.0, volume=1.0,
            stop_loss=1.0, take_profit=None, confidence=1.0,
        )]}

    def test_time_stop_closes_next_open(self):
        bars = flat_bars_with_entry(n=30)
        settings = StrategySettings("T", 1, max_holding_bars=3)
        session, _, _ = make_session(settings, bars, self._entry_signal())
        for bar in bars:
            session.on_bar(bar)
        # 入场在 bar20 开盘；bar20/21/22 收盘后持仓根数=3，bar23 开盘平仓。
        self.assertEqual(len(session.trades), 1)
        self.assertEqual(session.trades[0].exit_time, 23 * 86400.0)
        self.assertAlmostEqual(session.trades[0].exit_price, 100.0)

    def test_time_stop_respects_min_holding_bars(self):
        bars = flat_bars_with_entry(n=30)
        settings = StrategySettings(
            "T", 1, max_holding_bars=3, time_stop_min_bars=5
        )
        session, _, _ = make_session(settings, bars, self._entry_signal())
        for bar in bars:
            session.on_bar(bar)
        # 最小持仓 5 根未满足，bar23 不应触发；继续到 bar25 才满足。
        self.assertEqual(len(session.trades), 1)
        self.assertEqual(session.trades[0].exit_time, 25 * 86400.0)

    def test_partial_tp_reduces_volume_and_moves_breakeven(self):
        # bar21 冲高到 103，ATR≈2.14，TP1=102.14 触发；bar22 开盘 102.5 成交一半。
        # bar22 之后维持在保本价 100 上方，避免剩余仓位被保本止损提前扫出。
        high_bars = (102.5, 103.0, 101.0, 102.5)
        override = {21: (100.0, 103.0, 99.0, 102.0),
                    22: high_bars, 23: high_bars, 24: high_bars, 25: high_bars}
        bars = flat_bars_with_entry(n=26, override=override)
        settings = StrategySettings(
            "T", 1, partial_tp_fraction=0.5, partial_tp_atr=1.0
        )
        session, _, _ = make_session(settings, bars, self._entry_signal())
        for bar in bars:
            session.on_bar(bar)
        partial_trades = [t for t in session.trades if abs(t.volume - 0.5) < 1e-9]
        self.assertEqual(len(partial_trades), 1)
        self.assertAlmostEqual(partial_trades[0].exit_price, 102.5)
        self.assertEqual(len(session.positions), 1)
        pos = session.positions[0]
        self.assertAlmostEqual(pos.volume, 0.5)
        self.assertTrue(getattr(pos, "tp1_done", False))
        # 零成本下保本止损移到入场价 100。
        self.assertAlmostEqual(pos.stop_loss, 100.0, places=6)

    def test_breakeven_activation_on_profit(self):
        override = {21: (100.0, 103.0, 99.0, 102.0)}
        bars = flat_bars_with_entry(n=24, override=override)
        settings = StrategySettings("T", 1, breakeven_atr=1.0)
        session, _, _ = make_session(settings, bars, self._entry_signal())
        for bar in bars[:22]:
            session.on_bar(bar)
        pos = session.positions[0]
        self.assertTrue(getattr(pos, "breakeven_done", False))
        self.assertAlmostEqual(pos.stop_loss, 100.0, places=6)

    def test_checkpoint_roundtrip_preserves_exit_fields(self):
        override = {21: (100.0, 103.0, 99.0, 102.0)}
        bars = flat_bars_with_entry(n=26, override=override)
        settings = StrategySettings(
            "T", 1, partial_tp_fraction=0.5, partial_tp_atr=1.0,
            max_holding_bars=5,
        )
        session, engine, strategy = make_session(
            settings, bars, self._entry_signal()
        )
        for bar in bars[:22]:
            session.on_bar(bar)
        payload = json.loads(json.dumps(session.checkpoint()))
        self.assertTrue(payload["exit_queue"])
        pos_row = payload["positions"][0]
        self.assertIn("bars_held", pos_row)
        self.assertTrue(pos_row.get("tp1_queued"))
        self.assertEqual(pos_row["bars_held"], 2)

        restored = TradingSession.restore(
            payload, engine, strategy, settings
        )
        self.assertEqual(len(restored.exit_queue), 1)
        pos = restored.positions[0]
        self.assertTrue(getattr(pos, "tp1_queued", False))
        self.assertEqual(getattr(pos, "bars_held"), 2)
        # 恢复后继续，TP1 在 bar22 开盘成交。
        for bar in bars[22:]:
            restored.on_bar(bar)
        self.assertTrue(
            any(abs(t.volume - 0.5) < 1e-9 for t in restored.trades)
        )

    def test_old_checkpoint_without_new_fields_restores_defaults(self):
        bars = flat_bars_with_entry(n=22)
        settings = StrategySettings("T", 1)
        session, engine, strategy = make_session(
            settings, bars, self._entry_signal()
        )
        for bar in bars[:18]:
            session.on_bar(bar)
        payload = json.loads(json.dumps(session.checkpoint()))
        # 模拟旧版本检查点：无 exit_queue/regime_state，持仓无新增动态字段。
        payload.pop("exit_queue", None)
        payload.pop("regime_state", None)
        for row in payload["positions"]:
            for key in ("bars_held", "tp1_done", "tp1_queued",
                        "time_exit_queued", "breakeven_done"):
                row.pop(key, None)
        restored = TradingSession.restore(payload, engine, strategy, settings)
        self.assertEqual(restored.exit_queue, [])
        self.assertEqual(getattr(strategy, "_active_grid_keys", set()), set())
        if restored.positions:
            self.assertEqual(getattr(restored.positions[0], "bars_held", 0), 0)

    def test_cancel_pending_grid_keys(self):
        settings = StrategySettings("T", 1)
        session, _, _ = make_session(settings, [])
        session.pending = [
            Signal(datetime.now(timezone.utc), "T", SignalType.BUY,
                   metadata={"grid_key": "1:1"}),
            Signal(datetime.now(timezone.utc), "T", SignalType.BUY,
                   metadata={"grid_key": "1:2"}),
        ]
        removed = session.cancel_pending_grid_keys(["1:1"])
        self.assertEqual(removed, 1)
        self.assertEqual([s.metadata["grid_key"] for s in session.pending], ["1:2"])


# ---------------------------------------------------------------------------
# P1-3 网格生命周期
# ---------------------------------------------------------------------------

class GridLifecycleTests(unittest.TestCase):
    def test_dynamic_spacing_neutral_when_off(self):
        self.assertEqual(
            dynamic_grid_spacing(1.0, 2.0, 0.99, enabled=False), 1.0
        )
        widened = dynamic_grid_spacing(
            1.0, 2.0, 0.99, enabled=True, widen=0.5
        )
        self.assertGreater(widened, 1.0)
        # 低 ATR 分位不放大。
        self.assertAlmostEqual(
            dynamic_grid_spacing(1.0, 2.0, 0.2, enabled=True), 1.0
        )

    def test_trend_layer_cap_and_counter_trend(self):
        capped, is_capped = trend_layer_cap(
            3, adx=30, slope=0.8, enabled=True, trend_max_levels=1
        )
        self.assertEqual(capped, 1)
        self.assertTrue(is_capped)
        uncapped, flag = trend_layer_cap(
            3, adx=10, slope=0.1, enabled=True
        )
        self.assertEqual(uncapped, 3)
        self.assertFalse(flag)
        # 强上升趋势中禁止逆势卖出层。
        self.assertTrue(counter_trend_blocked(
            -1, 30, 0.8, enabled=True))
        self.assertFalse(counter_trend_blocked(
            1, 30, 0.8, enabled=True))

    def test_inventory_pressure_and_crowded_cap(self):
        pressure = inventory_pressure(
            long_volume=2.0, short_volume=0.0, total_layers=6, unit_volume=0.01
        )
        self.assertGreater(pressure, 1.0)
        orders = []
        for level in range(1, 4):
            orders.append(type("O", (), {
                "grid_key": f"1:{level}", "side": "long", "level": level,
            })())
        kept, removed = apply_inventory_cap(
            orders, pressure=5.0, threshold=1.0, crowded="long",
            max_crowded_layers=1,
        )
        self.assertEqual([o.grid_key for o in kept], ["1:1"])
        self.assertEqual(set(removed), {"1:2", "1:3"})

    def test_reconcile_cancels_stale_and_adds_new(self):
        existing = ["1:1", "1:2", "-1:1"]
        desired = [
            type("O", (), {"grid_key": "1:1"})(),
            type("O", (), {"grid_key": "1:3"})(),
        ]
        add, cancel = reconcile_target_book(existing, desired)
        self.assertEqual([o.grid_key for o in add], ["1:3"])
        self.assertEqual(set(cancel), {"1:2", "-1:1"})

    def test_build_grid_book_composes_and_target_book(self):
        book = build_grid_book(
            center=100.0, spacing=1.0, levels=3, price=100.0,
            atr=2.0, atr_rank=0.95, adx=32.0, slope=0.9,
            long_volume=2.0, short_volume=0.0, unit_volume=0.01,
            existing_keys=["1:1", "-1:1", "1:2", "1:3"],
            dynamic_spacing_enabled=True,
            trend_cap_enabled=True,
            inventory_threshold=1.0,
            trend_max_levels=1,
            inventory_max_crowded_layers=1,
        )
        # 强趋势限层为 1；动态间距放大；库存超阈值。
        self.assertEqual(book.max_layers, 1)
        self.assertTrue(book.trend_capped)
        self.assertTrue(book.dynamic_spacing)
        self.assertGreater(book.spacing, 1.0)
        self.assertGreater(book.inventory_pressure, 1.0)
        self.assertEqual(book.crowded_side, "long")
        # 旧的深层/反向键应进入撤销列表。
        self.assertTrue(book.cancel_keys)
        target = book.to_target_book()
        self.assertEqual(len(target.buy_targets), len(book.orders) // 2)
        self.assertGreaterEqual(target.inventory_pressure, 1.0)

    def test_build_grid_book_default_neutral(self):
        book = build_grid_book(
            center=100.0, spacing=1.0, levels=3, price=100.0,
            atr=2.0, atr_rank=0.3, adx=10.0, slope=0.1,
        )
        self.assertEqual(book.max_layers, 3)
        self.assertAlmostEqual(book.spacing, 1.0)
        self.assertFalse(book.trend_capped)
        self.assertFalse(book.dynamic_spacing)
        self.assertEqual(book.cancel_keys, [])
        # 每层双向，且价位过滤后仍有挂单。
        self.assertEqual(len(book.orders), 6)


if __name__ == "__main__":
    unittest.main()
