"""品种收敛（BTC/XAU × MT5）与多策略状态隔离的离线回归测试。"""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from inv.domain.models import Bar
from inv.domain.settings import StrategySettings
from inv.执行状态库 import ExecutionStateStore
from inv.实盘适配 import MT5Adapter, LiveRunner, ACCOUNT_RISK_KEY

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / 'config' / '公开运行配置.json'
ACCEPTANCE_PATH = REPO_ROOT / 'reports' / '改造验证' / '策略验收结论.json'

INFO = SimpleNamespace(trade_tick_size=.01, volume_min=.01, volume_max=10000, volume_step=.01,
                       trade_contract_size=1, point=.01, digits=2, trade_tick_value=.01,
                       trade_stops_level=0, trade_freeze_level=0, filling_mode=1)


def _historical_bars(n=250):
    return [Bar(1704067200 + i * 86400, 100 + i * .1, 101 + i * .1, 99 + i * .1, 100 + i * .1)
            for i in range(n)]


def _rates(now, n=200, price=100.0, spread=1):
    dtype = [('time', 'i8'), ('open', 'f8'), ('high', 'f8'), ('low', 'f8'),
             ('close', 'f8'), ('spread', 'i4'), ('tick_volume', 'i4')]
    return np.array([(now - (n - i) * 86400, price, price + 1, price - 1, price, spread, 10)
                     for i in range(n)], dtype=dtype)


def _module(now, *, positions=(), orders=(), equity=5000.0, margin=0.0, margin_mode=2, sent=None):
    sent = [] if sent is None else sent

    def order_send(request):
        sent.append(request)
        return SimpleNamespace(retcode=10009, order=len(sent), comment='完成')

    return SimpleNamespace(
        account_info=lambda: SimpleNamespace(equity=equity, margin=margin, currency='USD', margin_mode=margin_mode),
        symbol_info=lambda symbol: INFO,
        symbol_info_tick=lambda symbol: SimpleNamespace(bid=100.0, ask=100.01, time=now),
        positions_get=lambda: tuple(positions),
        orders_get=lambda: tuple(orders),
        order_check=lambda request: SimpleNamespace(retcode=0),
        order_send=order_send,
        history_deals_get=lambda a, b: (),
        history_orders_get=lambda a, b: (),
        copy_rates_from_pos=lambda symbol, tf, start, count: _rates(now),
        order_calc_margin=lambda side, symbol, volume, price: volume * price / 10,
        TIMEFRAME_D1=1440, TIMEFRAME_H4=16388,
    )


def _strategy(family='trend', signals=None):
    return SimpleNamespace(family=family, state=SimpleNamespace(position=0.0),
                           _calc_atr=lambda *args: None,
                           compute_signals=lambda bars, i, settings: list(signals or []))


class SymbolConvergenceTests(unittest.TestCase):
    def test_runtime_config_only_enables_btc_and_xau(self):
        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        self.assertEqual(list(config['symbols']), ['BTC', 'XAU'])
        self.assertNotIn('ETH', config['symbols'])
        # 券商实际品种名带后缀（Exness 模拟盘为 BTCUSDm / XAUUSDm），只要求基础代码正确
        self.assertTrue(config['symbols']['BTC'].startswith('BTCUSD'))
        self.assertTrue(config['symbols']['XAU'].startswith('XAUUSD'))
        self.assertEqual(config['portfolio_weights'], {'BTC': 0.5, 'XAU': 0.5})

    def test_magic_namespace_is_derived_from_configured_symbols(self):
        import 交易运行
        config = {'magic': 260922, 'symbols': {'BTC': 'BTCUSD', 'XAU': 'XAUUSD'}}
        self.assertEqual(交易运行.strategy_magic(config, 'BTC'), 260922)
        self.assertEqual(交易运行.strategy_magic(config, 'XAU'), 260923)
        self.assertNotEqual(交易运行.strategy_magic(config, 'BTC'), 交易运行.strategy_magic(config, 'XAU'))
        with self.assertRaises(ValueError):
            交易运行.strategy_magic(config, 'ETH')

    def test_portfolio_weights_are_configurable_and_validated(self):
        import 交易运行
        base = {'magic': 1, 'symbols': {'BTC': 'BTCUSD', 'XAU': 'XAUUSD'}}
        self.assertEqual(交易运行.portfolio_weights(base), {'BTC': 0.5, 'XAU': 0.5})
        configured = {**base, 'portfolio_weights': {'BTC': 0.7, 'XAU': 0.2}}
        self.assertEqual(交易运行.portfolio_weights(configured), {'BTC': 0.7, 'XAU': 0.2})
        for bad in (
            {**base, 'portfolio_weights': {'BTC': 0.6, 'XAU': 0.6}},
            {**base, 'portfolio_weights': {'BTC': 0.5}},
            {**base, 'portfolio_weights': {'BTC': 0.5, 'XAU': 0.5, 'ETH': 0.1}},
            {**base, 'portfolio_weights': {'BTC': -0.1, 'XAU': 0.5}},
            {**base, 'portfolio_weights': {'BTC': 0.0, 'XAU': 0.0}},
        ):
            with self.assertRaises(ValueError):
                交易运行.portfolio_weights(bad)
        with self.assertRaises(ValueError):
            交易运行.portfolio_weights({**base, 'symbols': {}})

    def test_accepted_candidates_excludes_eth_and_respects_gates(self):
        import 交易运行
        decisions = json.loads(ACCEPTANCE_PATH.read_text(encoding='utf-8'))
        current_hash = 交易运行.implementation_hash()
        # 源码改动会使实现哈希与旧封存结论不一致，旧候选不得被接纳。
        accepted = 交易运行.accepted_candidates(decisions, ['BTC', 'XAU'], current_hash)
        self.assertNotIn('ETH', accepted)
        self.assertEqual(accepted, {})  # BTC 双门禁未过、XAU 无候选：收敛后没有实盘候选，保持 Paper

        choice = {'family': 'breakout', 'timeframe': 'H4', 'params': {'entry': 1.5, 'stop': 2}}
        synthetic = {
            'BTC': {'economic_pass': True, 'provenance_pass': True, 'implementation_hash': 'h', 'research_candidate': choice},
            'ETH': {'economic_pass': True, 'provenance_pass': True, 'implementation_hash': 'h', 'research_candidate': choice},
            'XAU': {'economic_pass': False, 'provenance_pass': True, 'implementation_hash': 'h', 'research_candidate': choice},
        }
        self.assertEqual(交易运行.accepted_candidates(synthetic, ['BTC', 'XAU'], 'h'), {'BTC': choice})
        self.assertEqual(交易运行.accepted_candidates(synthetic, ['BTC', 'XAU'], 'other'), {})

    def test_live_portfolio_plan_uses_config_order_magic_and_weight(self):
        import 交易运行
        config = {'magic': 100, 'symbols': {'BTC': 'BTCUSD', 'XAU': 'XAUUSD'},
                  'portfolio_weights': {'BTC': 0.7, 'XAU': 0.3}}
        choices = {
            'BTC': {'family': 'breakout', 'timeframe': 'H4', 'params': {}},
            'XAU': {'family': 'turtle', 'timeframe': 'D1', 'params': {}},
            'ETH': {'family': 'breakout', 'timeframe': 'D1', 'params': {}},
        }
        plan = 交易运行.live_portfolio_plan(config, choices, 交易运行.portfolio_weights(config))
        self.assertEqual([(row[0], row[1], row[2]) for row in plan],
                         [('BTC', 100, 0.7), ('XAU', 101, 0.3)])
        only_btc = 交易运行.live_portfolio_plan(config, {'BTC': choices['BTC']}, 交易运行.portfolio_weights(config))
        self.assertEqual(len(only_btc), 1)
        self.assertEqual(only_btc[0][0], 'BTC')

    def test_cli_rejects_eth_and_accepts_xau(self):
        import 交易运行
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.dict(sys.modules, {'MetaTrader5': None}):
            with self.assertRaises(SystemExit) as ctx:
                交易运行.main(['--mode', 'paper', '--symbol', 'ETH'])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn('不支持的品种', err.getvalue())
        self.assertIn('BTC、XAU', err.getvalue())

        for symbol in ('BTC', 'XAU'):
            history = {(symbol, 'D1'): (_historical_bars(), {})}
            with patch('交易运行.save'), patch('交易运行.aligned_history', return_value=history), \
                    patch('sys.stdout', new=io.StringIO()):
                self.assertEqual(交易运行.main(['--mode', 'paper', '--symbol', symbol, '--family', 'turtle']), 0)

    def test_live_gate_stays_closed_for_btc_xau_after_convergence(self):
        import 交易运行
        # 真实验收结论：BTC 封存失败、XAU 无候选；ETH 虽通过但已移出运行品种。
        for args in (
            ['--mode', 'live', '--symbol', 'BTC', '--timeframe', 'H4', '--family', 'breakout', '--live-enabled'],
            ['--mode', 'live', '--symbol', 'XAU', '--timeframe', 'D1', '--family', 'turtle', '--live-enabled'],
            ['--mode', 'live', '--portfolio', '--live-enabled'],
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), patch.dict(sys.modules, {'MetaTrader5': None}):
                with self.assertRaises(SystemExit):
                    交易运行.main(args)
            self.assertIn('保持 Paper', err.getvalue())

    def test_live_gate_opens_only_for_configured_eligible_candidate(self):
        import 交易运行
        current_hash = 交易运行.implementation_hash()
        choice = {'family': 'breakout', 'timeframe': 'H4',
                  'params': {'spacing': 0.3, 'levels': 5, 'entry': 1.5, 'stop': 2, 'trend_adx': 20}}
        decisions = {
            'BTC': {'economic_pass': True, 'provenance_pass': True,
                    'implementation_hash': current_hash, 'research_candidate': choice},
            'ETH': {'economic_pass': True, 'provenance_pass': True,
                    'implementation_hash': current_hash, 'research_candidate': choice},
        }
        with tempfile.TemporaryDirectory() as directory:
            acceptance = Path(directory) / '验收.json'
            acceptance.write_text(json.dumps(decisions, ensure_ascii=False), encoding='utf-8')
            # 通过门禁后只到环境变量检查，不连接或启动 MT5。
            fake_mt5 = SimpleNamespace()
            env = {'MT5_LOGIN': '', 'MT5_PASSWORD': '', 'MT5_SERVER': ''}
            err = io.StringIO()
            with patch.dict(sys.modules, {'MetaTrader5': fake_mt5}), patch.dict(os.environ, env), \
                    contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    交易运行.main(['--mode', 'live', '--symbol', 'BTC', '--timeframe', 'H4',
                                   '--family', 'breakout', '--live-enabled', '--acceptance', str(acceptance)])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn('需要 MT5_LOGIN、MT5_PASSWORD、MT5_SERVER 环境变量', err.getvalue())

            # 同一份验收里 ETH 即使双门禁通过，也会因不在 symbols 中被剔除。
            accepted = 交易运行.accepted_candidates(decisions, list(交易运行.config_symbols(
                json.loads(CONFIG_PATH.read_text(encoding='utf-8')))), current_hash)
            self.assertEqual(list(accepted), ['BTC'])


class LiveRunnerIsolationTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())

    def test_state_keys_are_namespaced_per_strategy(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            module = _module(self.now)
            adapter = MT5Adapter(module, store, enabled=True)
            r1 = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42), allocation=1.0)
            r2 = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST2', 43), allocation=1.0)
            r1.grid_slots['x'] = 'grid1'
            r2.grid_slots['y'] = 'grid2'
            self.assertEqual(r1.cycle()['status'], '周期完成')
            self.assertEqual(r2.cycle()['status'], '周期完成')

            values = store.values
            self.assertNotIn('risk', values)
            self.assertNotIn('grid_slots', values)
            self.assertIn('risk:42:TEST', values)
            self.assertIn('risk:43:TEST2', values)
            self.assertIn(ACCOUNT_RISK_KEY, values)
            self.assertIn('last_bar:42:TEST:D1', values)
            self.assertIn('last_bar:43:TEST2:D1', values)
            # 两个 Runner 的网格槽位互不覆盖
            self.assertEqual(values['grid_slots:42:TEST'], {'x': 'grid1'})
            self.assertEqual(values['grid_slots:43:TEST2'], {'y': 'grid2'})

    def test_account_risk_guard_blocks_all_strategies(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            store.set(ACCOUNT_RISK_KEY, dict(peak=10000.0, day_equity=5000.0, day=int(self.now // 86400),
                                             halted=False, reason='', previous_equity=5000.0, daily_halted=False))
            store.flush()
            sent = []
            module = _module(self.now, sent=sent)
            adapter = MT5Adapter(module, store, enabled=True)
            r1 = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42), allocation=1.0)
            out1 = r1.cycle()
            self.assertEqual(out1['status'], '风险暂停')
            self.assertIn('最大回撤', out1['reason'])
            self.assertEqual(sent, [])
            self.assertTrue(store.get(ACCOUNT_RISK_KEY)['halted'])

            # 账户级停机后，另一策略即使自身风控状态全新也必须一起停手
            r2 = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST2', 43), allocation=1.0)
            out2 = r2.cycle()
            self.assertEqual(out2['status'], '风险暂停')
            self.assertIn('最大回撤', out2['reason'])
            self.assertEqual(sent, [])

    def test_account_risk_guard_daily_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            store.set(ACCOUNT_RISK_KEY, dict(peak=5000.0, day_equity=5000.0, day=int(self.now // 86400),
                                             halted=False, reason='', previous_equity=5000.0, daily_halted=False))
            store.flush()
            sent = []
            module = _module(self.now, equity=4700.0, sent=sent)
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42), allocation=1.0)
            out = runner.cycle()
            self.assertEqual(out['status'], '风险暂停')
            self.assertIn('当日亏损', out['reason'])
            self.assertEqual(sent, [])

    def test_strategy_bucket_risk_is_isolated(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            # 策略 42 的资金桶峰值过高（桶权益=5000*0.4=2000），只应暂停该策略
            store.set('risk:42:TEST', dict(peak=10000.0, day_equity=2000.0, day=int(self.now // 86400),
                                           halted=False, reason='', previous_equity=2000.0, daily_halted=False))
            store.flush()
            module = _module(self.now)
            adapter = MT5Adapter(module, store, enabled=True)
            r1 = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42), allocation=0.4)
            out1 = r1.cycle()
            self.assertEqual(out1['status'], '风险暂停')
            self.assertIn('最大回撤', out1['reason'])
            self.assertFalse(store.get(ACCOUNT_RISK_KEY)['halted'])

            r2 = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST2', 43), allocation=0.6)
            out2 = r2.cycle()
            self.assertEqual(out2['status'], '周期完成')

    def test_same_symbol_other_magic_position_still_rejected(self):
        pos = SimpleNamespace(symbol='TEST', magic=999, type=0, volume=0.1, ticket=5,
                              sl=0.0, tp=0.0, price_open=100.0, comment='')
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            module = _module(self.now, positions=[pos])
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42))
            with self.assertRaisesRegex(RuntimeError, '同品种存在其他策略持仓'):
                runner.cycle()

    def test_grid_still_requires_hedging_account(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            module = _module(self.now, margin_mode=1)
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(module, adapter, _strategy('adaptive_grid'), StrategySettings('TEST', 42))
            with self.assertRaisesRegex(RuntimeError, '需要 MT5 对冲持仓账户'):
                runner.cycle()

    def test_legacy_global_state_keys_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            store.set('risk', dict(peak=5000.0, day_equity=5000.0))
            store.flush()
            module = _module(self.now)
            adapter = MT5Adapter(module, store, enabled=True)
            with self.assertRaisesRegex(RuntimeError, '旧版全局状态键'):
                LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42))

    def test_invalid_allocation_rejected(self):
        module = _module(self.now)
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            for bad in (0.0, -0.5, 1.5):
                with self.assertRaises(ValueError):
                    LiveRunner(module, adapter, _strategy(), StrategySettings('TEST', 42), allocation=bad)


if __name__ == '__main__':
    unittest.main()