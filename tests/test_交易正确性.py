"""覆盖旧测试遗漏的成交时序、库存与风险边界。"""
import unittest
from types import SimpleNamespace

from inv.backtest.engine import BacktestEngine
from inv.domain.models import Bar, Signal, SignalType
from inv.domain.settings import StrategySettings
from inv.strategy.base import BaseStrategy, CompositeStrategy
from core.risk import RiskCoordinator, RiskSnapshot
from core.domain import RiskSettings


class Scripted(BaseStrategy):
    def __init__(self, signals):
        super().__init__("测试", "TEST")
        self.signals = signals

    def compute_signals(self, bars, current_index, settings):
        return [Signal(self._get_timestamp(bars, current_index), self.symbol, **s)
                for s in self.signals.get(current_index, [])]


class CorrectnessTests(unittest.TestCase):
    def run_case(self, bars, signals):
        return BacktestEngine(5000, 0, 0).run(
            Scripted(signals), bars, StrategySettings("TEST", 1))

    def test_next_open_not_signal_price(self):
        result = self.run_case([Bar(0, 10, 10, 10, 10), Bar(1, 12, 12, 12, 12)],
            {0: [dict(signal_type=SignalType.BUY, price=10, volume=1)]})
        self.assertEqual(result.trades[0].entry_price, 12)
        self.assertEqual(result.diagnostics["final_equity"], 5000)

    def test_same_side_does_not_destroy_inventory(self):
        result = self.run_case([Bar(i, 10, 10, 10, 10) for i in range(4)],
            {i: [dict(signal_type=SignalType.BUY, volume=1)] for i in range(3)})
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.diagnostics["final_equity"], 5000)

    def test_stop_precedes_target_and_gap_is_not_free(self):
        signal = {0: [dict(signal_type=SignalType.BUY, volume=1, stop_loss=9, take_profit=11)]}
        result = self.run_case([Bar(0, 10, 10, 10, 10), Bar(1, 10, 12, 8, 10)], signal)
        self.assertEqual(result.trades[0].exit_price, 9)
        result = self.run_case([Bar(0, 10, 10, 10, 10), Bar(1, 10, 10, 10, 10),
                               Bar(2, 7, 8, 6, 7)], signal)
        self.assertEqual(result.trades[0].exit_price, 7)

    def test_composite_timestamp_and_reset(self):
        child = Scripted({})
        combo = CompositeStrategy("合成", "TEST", [child])
        bars = [Bar(i, 10, 10, 10, 10) for i in range(3)]
        self.assertEqual(combo.compute_signals(bars, 0, StrategySettings("TEST", 1))[0].timestamp.timestamp(), 0)
        child.state.position = 3
        combo.reset_state()
        self.assertEqual(child.state.position, 0)

    def test_invalid_equity_and_generator_pending_count(self):
        def snapshot(equity, orders=()):
            return RiskSnapshot("测试", 1, equity, 100, 1000, 10, 10, orders=orders)
        for equity in (0, -1, float("nan"), float("inf"), None):
            self.assertFalse(RiskCoordinator().assess(snapshot(equity), RiskSettings()).allowed)
        orders = (SimpleNamespace(type=0, volume_current=1) for _ in range(2))
        decision = RiskCoordinator().assess(snapshot(100, orders), RiskSettings(max_open_orders=1))
        self.assertFalse(decision.allowed)


if __name__ == "__main__":
    unittest.main()
