"""海龟策略统一注册与突破固定止盈开关的回归测试。"""
from __future__ import annotations

import importlib.util
import io
import random
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from inv.backtest.engine import BacktestEngine
from inv.domain.models import Bar, SignalType, SymbolSpec
from inv.domain.settings import StrategySettings
from inv.strategy import BreakoutStrategy, DonchianTurtleStrategy, MomentumStrategy, StrategyManager
from inv.strategy.turtle import donchian_features
from inv.实盘适配 import LiveRunner, MT5Adapter
from inv.执行状态库 import ExecutionStateStore

ROOT = Path(__file__).resolve().parents[1]


class RegistrationAndSelectionTests(unittest.TestCase):
    def test_existing_registrations_unchanged_and_turtle_aliases_registered(self):
        self.assertIs(StrategyManager.get_strategy_class("breakout"), BreakoutStrategy)
        self.assertIs(StrategyManager.get_strategy_class("momentum"), MomentumStrategy)
        # 实盘适配层按 family 判网格账户/持仓隔离，主干三族都必须暴露 family 属性
        self.assertEqual(BreakoutStrategy("breakout", "TEST").family, "breakout")
        self.assertEqual(MomentumStrategy("momentum", "TEST").family, "momentum")
        self.assertEqual(DonchianTurtleStrategy("turtle", "TEST").family, "turtle")
        # v0.1 精简：均值回归/网格与 donchian_turtle 重复别名均已归档/清理
        for removed in ("donchian", "trend", "bollinger", "grid_trading",
                        "mean_reversion", "grid", "donchian_turtle", "regime_adaptive"):
            self.assertIsNone(StrategyManager.get_strategy_class(removed))
        self.assertIs(StrategyManager.get_strategy_class("turtle"), DonchianTurtleStrategy)
        self.assertEqual(
            sorted(StrategyManager.list_available()), ["breakout", "momentum", "turtle"])
        instance = StrategyManager.create("turtle", "TEST")
        self.assertIsInstance(instance, DonchianTurtleStrategy)
        self.assertEqual(instance.strategy_id, "turtle")
        self.assertEqual(instance.family, "turtle")
        configured = StrategyManager.create(
            "turtle", "TEST",
            entry_n=55, exit_n=20, stop_atr=2.5, use_trend_filter=True, max_atr_rank=0.98,
        )
        self.assertEqual((configured.entry_n, configured.exit_n, configured.stop_atr), (55, 20, 2.5))
        self.assertTrue(configured.use_trend_filter)
        self.assertEqual(configured.max_atr_rank, 0.98)

    def test_research_script_reuses_shared_turtle_implementation(self):
        script = ROOT / "scripts" / "唐奇安增强研究.py"
        spec = importlib.util.spec_from_file_location("唐奇安增强研究_test", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertIs(module.DonchianTurtleStrategy, DonchianTurtleStrategy)
        self.assertIs(module.donchian_features, donchian_features)

    def test_trading_entry_selects_turtle_in_paper_and_backtest(self):
        import 交易运行

        strategy = 交易运行.build_strategy("turtle", "TEST")
        self.assertIsInstance(strategy, DonchianTurtleStrategy)
        self.assertEqual(
            交易运行.turtle_parameters({}),
            {"entry_n": 20, "exit_n": 10, "stop_atr": 2.0, "use_trend_filter": False, "max_atr_rank": 1.0},
        )
        self.assertEqual(
            交易运行.turtle_parameters({
                "entry_n": None, "exit_n": "", "stop_atr": None,
                "max_atr_rank": "", "use_trend_filter": "false",
            }),
            {"entry_n": 20, "exit_n": 10, "stop_atr": 2.0, "use_trend_filter": False, "max_atr_rank": 1.0},
        )
        configured = 交易运行.build_strategy(
            "turtle", "TEST",
            params={"entry_n": 55, "exit_n": 20, "stop_atr": 2.5,
                    "use_trend_filter": True, "max_atr_rank": 0.98},
        )
        self.assertEqual((configured.entry_n, configured.exit_n, configured.stop_atr), (55, 20, 2.5))
        self.assertTrue(configured.use_trend_filter)
        self.assertEqual(configured.max_atr_rank, 0.98)
        self.assertEqual(tuple(交易运行.TRADING_FAMILIES), ("momentum", "turtle", "breakout"))
        self.assertNotIn("donchian_turtle", 交易运行.TRADING_FAMILIES)
        with self.assertRaises(ValueError):
            交易运行.build_strategy("regime_adaptive", "TEST")
        with self.assertRaises(ValueError):
            交易运行.build_strategy("donchian_turtle", "TEST")
        config = {"magic": 1000, "symbols": {"BTC": "BTCUSD", "XAU": "XAUUSD"}}
        self.assertNotEqual(
            交易运行.bypass_magic(config, "BTC", "turtle"),
            交易运行.bypass_magic(config, "BTC", "momentum"),
        )

        bars = [Bar(float(i), 100 + i * 0.1, 101 + i * 0.1, 99 + i * 0.1, 100 + i * 0.1)
                for i in range(250)]
        history = {("BTC", "D1"): (bars, {})}
        with patch("交易运行.save"), patch("交易运行.aligned_history", return_value=history), \
                patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(交易运行.main(["--mode", "paper", "--symbol", "BTC", "--family", "turtle"]), 0)
            self.assertEqual(交易运行.main(["--mode", "backtest", "--symbol", "BTC", "--family", "breakout"]), 0)

    def test_live_runner_runs_shared_turtle_strategy(self):
        import 交易运行

        now = int(time.time())
        info = SimpleNamespace(
            trade_tick_size=.01, volume_min=.01, volume_max=10000, volume_step=.01,
            trade_contract_size=1, point=.01, digits=2, trade_tick_value=.01,
            trade_stops_level=0, trade_freeze_level=0, filling_mode=1,
        )
        dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"),
                 ("close", "f8"), ("spread", "i4"), ("tick_volume", "i4")]
        rates = np.array(
            [(now - (200 - i) * 86400, 100 + i * .1, 101 + i * .1, 99 + i * .1, 100 + i * .1, 1, 10)
             for i in range(200)],
            dtype=dtype,
        )
        module = SimpleNamespace(
            account_info=lambda: SimpleNamespace(equity=5000, margin=0, currency="USD", margin_mode=2),
            symbol_info=lambda symbol: info,
            symbol_info_tick=lambda symbol: SimpleNamespace(bid=100.0, ask=100.01, time=now),
            positions_get=lambda: (),
            orders_get=lambda: (),
            order_check=lambda request: SimpleNamespace(retcode=0),
            order_send=lambda request: SimpleNamespace(retcode=10009, order=1, comment="完成"),
            history_deals_get=lambda a, b: (),
            history_orders_get=lambda a, b: (),
            copy_rates_from_pos=lambda symbol, tf, start, count: rates,
            order_calc_margin=lambda side, symbol, volume, price: volume * price / 10,
            TIMEFRAME_D1=1440,
            TIMEFRAME_H4=16388,
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / "状态.json")
            adapter = MT5Adapter(module, store, enabled=True)
            strategy = 交易运行.build_strategy("turtle", "TEST")
            runner = LiveRunner(module, adapter, strategy, StrategySettings("TEST", 42))
            self.assertEqual(runner.cycle()["status"], "周期完成")


class BreakoutTakeProfitTests(unittest.TestCase):
    @staticmethod
    def _bars(up: bool = True) -> list[Bar]:
        bars = [Bar(float(i), 100.0, 101.0, 99.0, 100.0) for i in range(39)]
        if up:
            bars.append(Bar(39.0, 100.0, 106.0, 100.0, 105.0))
        else:
            bars.append(Bar(39.0, 100.0, 101.0, 94.0, 95.0))
        return bars

    def test_breakout_default_take_profit_matches_previous_formula(self):
        settings = StrategySettings("TEST", 1)
        for up in (True, False):
            bars = self._bars(up)
            signal = BreakoutStrategy("b", "TEST").compute_signals(bars, 39, settings)[0]
            direction = 1 if up else -1
            self.assertEqual(signal.signal_type, SignalType.BUY if up else SignalType.SELL)
            atr = BreakoutStrategy._calc_atr(bars, 39, settings.atr_period)
            self.assertAlmostEqual(signal.stop_loss, signal.price - direction * atr * settings.breakout_atr_mult)
            self.assertAlmostEqual(signal.take_profit, signal.price + direction * atr * settings.breakout_atr_mult * 2)
            # 通道只取当根之前 20 根，当前 K 线 high=106/low=94 不进入通道。
            self.assertEqual(signal.metadata["channel_high"], 101.0)
            self.assertEqual(signal.metadata["channel_low"], 99.0)

        custom = replace(settings, breakout_atr_mult=3.0)
        bars = self._bars(True)
        signal = BreakoutStrategy("b", "TEST").compute_signals(bars, 39, custom)[0]
        atr = BreakoutStrategy._calc_atr(bars, 39, custom.atr_period)
        self.assertAlmostEqual(signal.take_profit, signal.price + atr * 3.0 * 2)

    def test_breakout_take_profit_can_be_disabled_by_none_or_zero(self):
        settings = StrategySettings("TEST", 1)
        for disabled_mult in (None, 0.0, -1.0):
            disabled = replace(settings, breakout_take_profit_mult=disabled_mult)
            for up in (True, False):
                bars = self._bars(up)
                enabled_signal = BreakoutStrategy("b", "TEST").compute_signals(bars, 39, settings)[0]
                signal = BreakoutStrategy("b", "TEST").compute_signals(bars, 39, disabled)[0]
                self.assertIsNone(signal.take_profit)
                self.assertEqual(signal.stop_loss, enabled_signal.stop_loss)
                self.assertEqual(signal.metadata, enabled_signal.metadata)

    def test_legacy_settings_parses_take_profit_toggle(self):
        base = {"symbol": "TEST", "magic": 1}
        self.assertEqual(StrategySettings.from_legacy(base).breakout_take_profit_mult, 2.0)
        self.assertIsNone(StrategySettings.from_legacy({**base, "breakout_take_profit_mult": None}).breakout_take_profit_mult)
        self.assertEqual(StrategySettings.from_legacy({**base, "breakout_take_profit_mult": 0}).breakout_take_profit_mult, 0.0)
        self.assertIsNone(StrategySettings.from_legacy({**base, "breakout_take_profit_mult": ""}).breakout_take_profit_mult)

    def test_factory_preserves_disabled_take_profit(self):
        import 交易运行

        defaults = 交易运行.trading_settings("breakout", "BTCUSDm", 1, {})
        self.assertEqual(defaults.breakout_take_profit_mult, 2.0)
        disabled = 交易运行.trading_settings(
            "breakout", "BTCUSDm", 1, {"breakout_take_profit_mult": None})
        self.assertIsNone(disabled.breakout_take_profit_mult)
        blank = 交易运行.trading_settings(
            "breakout", "BTCUSDm", 1, {"breakout_take_profit_mult": ""})
        self.assertIsNone(blank.breakout_take_profit_mult)
        zero = 交易运行.trading_settings(
            "breakout", "BTCUSDm", 1, {"breakout_take_profit_mult": 0})
        self.assertEqual(zero.breakout_take_profit_mult, 0)
        self.assertEqual(
            交易运行.trading_settings("breakout", "BTCUSDm", 1, {"breakout_lookback": None}).breakout_lookback,
            20,
        )

    def test_breakout_disabled_does_not_trigger_fixed_take_profit_but_enabled_does(self):
        settings = StrategySettings("TEST", 1)
        entry_bars = self._bars(True)
        signal = BreakoutStrategy("b", "TEST").compute_signals(entry_bars, 39, settings)[0]
        take_profit = signal.take_profit
        self.assertIsNotNone(take_profit)
        spec = SymbolSpec("TEST", .01, .01, 10000, .01, contract_size=1, tick_size=.01, tick_value=.01)
        expected_take_profit = spec.ticks_to_price(spec.price_to_ticks(take_profit))
        bars = entry_bars + [
            Bar(40.0, 105.0, take_profit + 5.0, 104.0, 105.5),
            Bar(41.0, 105.5, 105.5, 105.5, 105.5),
        ]
        engine = BacktestEngine(commission_pct=0.0, slippage_pct=0.0)
        enabled = engine.run(BreakoutStrategy("b", "TEST"), bars, settings, spec)
        disabled = engine.run(
            BreakoutStrategy("b", "TEST"), bars,
            replace(settings, breakout_take_profit_mult=None), spec,
        )
        self.assertGreaterEqual(len(enabled.trades), 1)
        self.assertGreaterEqual(len(disabled.trades), 1)
        self.assertEqual(enabled.trades[0].exit_time, 40.0)
        self.assertAlmostEqual(enabled.trades[0].exit_price, expected_take_profit)
        self.assertEqual(disabled.trades[0].exit_time, 41.0)
        self.assertAlmostEqual(disabled.trades[0].exit_price, 105.5)


class CausalityTests(unittest.TestCase):
    @staticmethod
    def _sample_bars(n: int = 260) -> list[Bar]:
        rng = random.Random(7)
        bars, price = [], 100.0
        for i in range(n):
            close = price * (1 + rng.gauss(0, 0.01))
            bars.append(Bar(float(i * 86400), price, max(price, close) * 1.01,
                            min(price, close) * 0.99, close))
            price = close
        return bars

    def test_turtle_features_and_signals_are_causal(self):
        bars = self._sample_bars()
        features = donchian_features(bars)
        changed = bars[:200] + [replace(b, close=b.close * 100, high=b.high * 100) for b in bars[200:]]
        self.assertEqual(donchian_features(changed)[:200], features[:200])
        self.assertEqual(donchian_features(bars[:200]), features[:200])

        settings = StrategySettings("TEST", 1)
        idx = 220
        strategy = DonchianTurtleStrategy("turtle", "TEST", features=features)
        full_signals = strategy.compute_signals(bars, idx, settings)
        strategy.reset_state()
        self.assertEqual(strategy.compute_signals(bars[:idx + 1], idx, settings), full_signals)
        online = DonchianTurtleStrategy("turtle", "TEST").compute_signals(bars[:idx + 1], idx, settings)
        self.assertEqual(online, full_signals)

    def test_breakout_signals_ignore_future_bars(self):
        settings = StrategySettings("TEST", 1)
        bars = BreakoutTakeProfitTests._bars(True)
        future = bars + [Bar(40.0, 200.0, 300.0, 100.0, 250.0), Bar(41.0, 250.0, 260.0, 240.0, 255.0)]
        current = BreakoutStrategy("b", "TEST").compute_signals(bars, 39, settings)
        with_future = BreakoutStrategy("b", "TEST").compute_signals(future, 39, settings)
        self.assertEqual(current, with_future)
        self.assertEqual(current[0].metadata["channel_high"], 101.0)


if __name__ == "__main__":
    unittest.main()
