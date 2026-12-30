# -*- coding: utf-8 -*-
"""模拟盘仓位自动适配测试：最小手数回退、单日亏损上限、5x 总仓位上限与家族隔离。"""
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from inv.domain.models import Signal, SignalType
from inv.domain.settings import StrategySettings
from inv.实盘适配 import LiveRunner, MT5Adapter
from inv.执行状态库 import ExecutionStateStore

CONFIG_PATH = Path(__file__).resolve().parents[1] / 'config' / '公开运行配置.json'
INFO = SimpleNamespace(trade_tick_size=.01, volume_min=.01, volume_max=10000, volume_step=.01,
                       trade_contract_size=1, point=.01, digits=2, trade_tick_value=.01,
                       trade_stops_level=0, trade_freeze_level=0, filling_mode=1)


def _rates(now, n=200, price=100.0):
    dtype = [('time', 'i8'), ('open', 'f8'), ('high', 'f8'), ('low', 'f8'),
             ('close', 'f8'), ('spread', 'i4'), ('tick_volume', 'i4')]
    return np.array([(now - (n - i) * 86400, price, price + 1, price - 1, price, 1, 10)
                     for i in range(n)], dtype=dtype)


def _module(now, *, positions=(), equity=3000.0, margin=0.0, margin_mode=2, sent=None):
    sent = [] if sent is None else sent

    def order_send(request):
        sent.append(request)
        return SimpleNamespace(retcode=10009, order=len(sent), comment='完成')

    return SimpleNamespace(
        account_info=lambda: SimpleNamespace(equity=equity, margin=margin, currency='USD', margin_mode=margin_mode),
        symbol_info=lambda symbol: INFO,
        symbol_info_tick=lambda symbol: SimpleNamespace(bid=100.0, ask=100.01, time=now),
        positions_get=lambda: tuple(positions),
        orders_get=lambda: (),
        order_check=lambda request: SimpleNamespace(retcode=0),
        order_send=order_send,
        history_deals_get=lambda a, b: (),
        history_orders_get=lambda a, b: (),
        copy_rates_from_pos=lambda symbol, tf, start, count: _rates(now),
        order_calc_margin=lambda side, symbol, volume, price: volume * price / 10,
        TIMEFRAME_D1=1440, TIMEFRAME_H4=16388,
    )


def _sell_signal(conf=0.001, sl=200.0, tp=None):
    return Signal(timestamp=datetime.now(), symbol='TEST', signal_type=SignalType.SELL,
                  price=100.0, stop_loss=sl, take_profit=tp, confidence=conf)


def _strategy(family='trend', signals=()):
    return SimpleNamespace(family=family, state=SimpleNamespace(position=0.0),
                           _calc_atr=lambda *args: None,
                           compute_signals=lambda bars, i, settings: list(signals))


class MinLotFallbackTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())

    def test_min_lot_fallback_opens_tiny_order_when_budget_below_min_lot(self):
        sent = []
        module = _module(self.now, sent=sent)
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            # 置信度极低 → 风险预算折算不足 0.01 手
            runner = LiveRunner(module, adapter, _strategy(signals=[_sell_signal()]),
                                StrategySettings('TEST', 42), min_lot_fallback=True)
            self.assertEqual(runner.cycle()['status'], '周期完成')
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]['volume'], 0.01)
            self.assertEqual(sent[0]['type'], 1)  # SELL 市价

    def test_fallback_disabled_keeps_skipping_zero_volume(self):
        sent = []
        module = _module(self.now, sent=sent)
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(module, adapter, _strategy(signals=[_sell_signal()]),
                                StrategySettings('TEST', 42), min_lot_fallback=False)
            self.assertEqual(runner.cycle()['status'], '周期完成')
            self.assertEqual(sent, [])

    def test_fallback_refuses_when_min_lot_loss_exceeds_daily_loss_cap(self):
        sent = []
        module = _module(self.now, sent=sent)
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            # 止损距离 20000 → 0.01 手止损亏损 $200 > 3000×5%=$150，拒绝开仓
            runner = LiveRunner(module, adapter, _strategy(signals=[_sell_signal(sl=20100.0)]),
                                StrategySettings('TEST', 42), min_lot_fallback=True)
            self.assertEqual(runner.cycle()['status'], '周期完成')
            self.assertEqual(sent, [])


class OtherMagicIsolationTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())

    def test_other_magic_position_rejected_by_default(self):
        pos = SimpleNamespace(symbol='TEST', magic=999, type=0, volume=0.1, ticket=5,
                              sl=0.0, tp=0.0, price_open=100.0, comment='')
        module = _module(self.now, positions=[pos])
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42))
            with self.assertRaisesRegex(RuntimeError, '同品种存在其他策略持仓'):
                runner.cycle()

    def test_hedging_account_allows_other_magic_when_enabled(self):
        pos = SimpleNamespace(symbol='TEST', magic=999, type=0, volume=0.1, ticket=5,
                              sl=0.0, tp=0.0, price_open=100.0, comment='')
        module = _module(self.now, positions=[pos], margin_mode=2)
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42),
                                allow_other_magic=True)
            self.assertEqual(runner.cycle()['status'], '周期完成')

    def test_netting_account_still_rejects_other_magic(self):
        pos = SimpleNamespace(symbol='TEST', magic=999, type=0, volume=0.1, ticket=5,
                              sl=0.0, tp=0.0, price_open=100.0, comment='')
        module = _module(self.now, positions=[pos], margin_mode=0)
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42),
                                allow_other_magic=True)
            with self.assertRaisesRegex(RuntimeError, '同品种存在其他策略持仓'):
                runner.cycle()


class RiskCapConfigTests(unittest.TestCase):
    def test_risk_cap_is_five_times(self):
        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        risk = config['risk']
        self.assertLessEqual(risk['max_leverage'], 5.0)
        self.assertLessEqual(risk['max_asset_exposure'], 5.0)
        self.assertLessEqual(risk['max_portfolio_exposure'], 5.0)
        self.assertLessEqual(risk['max_leverage'] * risk['max_margin_usage'], 5.0)

    def test_bypass_magic_is_unique_per_symbol_and_family(self):
        import 交易运行
        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        magics = [交易运行.bypass_magic(config, asset, family)
                  for asset in ('BTC', 'XAU') for family in ('trend', 'adaptive_grid')]
        self.assertEqual(len(magics), len(set(magics)))
        # 不与正常（非旁路）验收 magic 冲突
        normal = {交易运行.strategy_magic(config, asset) for asset in ('BTC', 'XAU')}
        self.assertTrue(normal.isdisjoint(magics))


if __name__ == '__main__':
    unittest.main()
