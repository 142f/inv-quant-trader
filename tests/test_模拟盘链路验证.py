# -*- coding: utf-8 -*-
"""模拟盘链路验证脚本的离线测试：只验证门禁与闭环逻辑，不连接真实 MT5。"""
import contextlib
import hashlib
import importlib.util
import io
import os
import sys
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / '模拟盘链路验证.py'


def _load_script():
    spec = importlib.util.spec_from_file_location('模拟盘链路验证', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DemoGuardTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_script()

    def test_accepts_demo_usd_with_algo_enabled(self):
        account = SimpleNamespace(trade_mode=0, currency='USD')
        terminal = SimpleNamespace(trade_allowed=True)
        self.mod.validate_demo_account(account, terminal)  # 不抛错即通过

    def test_rejects_real_account(self):
        account = SimpleNamespace(trade_mode=2, currency='USD')
        terminal = SimpleNamespace(trade_allowed=True)
        with self.assertRaises(RuntimeError) as ctx:
            self.mod.validate_demo_account(account, terminal)
        self.assertIn('模拟账户', str(ctx.exception))

    def test_rejects_non_usd_account(self):
        account = SimpleNamespace(trade_mode=0, currency='EUR')
        terminal = SimpleNamespace(trade_allowed=True)
        with self.assertRaises(RuntimeError) as ctx:
            self.mod.validate_demo_account(account, terminal)
        self.assertIn('USD', str(ctx.exception))

    def test_rejects_terminal_algo_trading_off(self):
        account = SimpleNamespace(trade_mode=0, currency='USD')
        terminal = SimpleNamespace(trade_allowed=False)
        with self.assertRaises(RuntimeError) as ctx:
            self.mod.validate_demo_account(account, terminal)
        self.assertIn('算法交易', str(ctx.exception))


class _FakeService:
    def __init__(self):
        self.permissions = {}
        self.cycles = 0

    def set_live_permission(self, strategy_id, allowed):
        self.permissions[strategy_id] = allowed

    def begin_cycle(self, strategy_id, max_actions):
        self.cycles += 1


class _FakeAdapter:
    """模拟 MT5Adapter.submit：按动作在内存中维护一条持仓。"""
    def __init__(self):
        self.service = _FakeService()
        self.positions = []
        self.mt5 = None

    def submit(self, key, request, strategy_id):
        token = 'inv' + hashlib.sha256(key.encode()).hexdigest()[:20]
        action = request.get('action')
        if action == 1 and 'position' not in request:
            self.positions.append(SimpleNamespace(ticket=1001, magic=request['magic'], comment=token,
                                                  sl=request.get('sl', 0.0), tp=request.get('tp', 0.0),
                                                  volume=request['volume']))
        elif action == 6:
            for pos in self.positions:
                if pos.ticket == request['position']:
                    pos.sl = request['sl']
        elif action == 1 and 'position' in request:
            self.positions = [p for p in self.positions if p.ticket != request['position']]
        return SimpleNamespace(retcode=10009, comment='ok', order=0)


class _FakeMT5:
    def __init__(self, adapter):
        self.adapter = adapter
        self.now = int(time.time())

    def symbol_select(self, symbol, enable=True):
        return True

    def symbol_info(self, symbol):
        return SimpleNamespace(trade_stops_level=0, trade_freeze_level=0, point=0.01, trade_tick_size=0.01,
                               digits=2, filling_mode=3, volume_min=0.01)

    def symbol_info_tick(self, symbol):
        return SimpleNamespace(ask=100.0, bid=99.8, time=self.now)

    def positions_get(self, symbol=None):
        return list(self.adapter.positions)


class VerifyFlowTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_script()
        self.adapter = _FakeAdapter()
        self.mt5 = _FakeMT5(self.adapter)

    def test_full_round_trip_passes_and_leaves_no_position(self):
        step = {}
        ok = self.mod._verify_symbol(self.mt5, self.adapter, '260922:TEST', 'TEST', 260922, step)
        self.assertTrue(ok)
        self.assertEqual(step['open_retcode'], 10009)
        self.assertEqual(step['trail_retcode'], 10009)
        self.assertTrue(step['sl_updated'])
        self.assertTrue(step['closed'])
        self.assertEqual(self.adapter.positions, [])

    def test_refuses_when_position_already_exists(self):
        self.adapter.positions.append(SimpleNamespace(ticket=1, magic=260922, comment='inv_x', sl=0, tp=0, volume=0.01))
        step = {}
        ok = self.mod._verify_symbol(self.mt5, self.adapter, '260922:TEST', 'TEST', 260922, step)
        self.assertFalse(ok)
        self.assertIn('已有', step['error'])

    def test_stale_tick_is_rejected(self):
        self.mt5.symbol_info_tick = lambda symbol: SimpleNamespace(ask=100.0, bid=99.8, time=0)
        step = {}
        ok = self.mod._verify_symbol(self.mt5, self.adapter, '260922:TEST', 'TEST', 260922, step)
        self.assertFalse(ok)
        self.assertIn('过期', step['error'])


class BypassAcceptanceGateTests(unittest.TestCase):
    """--bypass-acceptance 只对 DEMO 账户放行，且仍要求显式 --live-enabled。"""

    def test_bypass_still_requires_live_enabled(self):
        import 交易运行
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.dict(sys.modules, {'MetaTrader5': None}):
            with self.assertRaises(SystemExit) as ctx:
                交易运行.main(['--mode', 'live', '--symbol', 'BTC', '--timeframe', 'H4',
                               '--family', 'breakout', '--bypass-acceptance'])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn('--live-enabled', err.getvalue())

    def test_bypass_rejects_non_demo_account(self):
        import 交易运行
        fake = SimpleNamespace(
            initialize=lambda **kwargs: True,
            shutdown=lambda: None,
            account_info=lambda: SimpleNamespace(trade_mode=2, currency='USD', equity=1000.0, balance=1000.0),
            symbol_select=lambda *args: True,
        )
        env = {'MT5_LOGIN': '1', 'MT5_PASSWORD': 'x', 'MT5_SERVER': 's'}
        with patch.dict(sys.modules, {'MetaTrader5': fake}), patch.dict(os.environ, env):
            with self.assertRaises(RuntimeError) as ctx:
                交易运行.main(['--mode', 'live', '--symbol', 'BTC', '--timeframe', 'H4', '--family', 'breakout',
                               '--live-enabled', '--bypass-acceptance'])
        self.assertIn('模拟账户', str(ctx.exception))

    def test_bypass_still_blocks_fixed_grid(self):
        import 交易运行
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.dict(sys.modules, {'MetaTrader5': None}):
            with self.assertRaises(SystemExit) as ctx:
                交易运行.main(['--mode', 'live', '--symbol', 'BTC', '--timeframe', 'H4',
                               '--family', 'fixed_grid', '--live-enabled', '--bypass-acceptance'])
        self.assertEqual(ctx.exception.code, 2)
        # v0.1 精简后 fixed_grid 已不在可选家族中（argparse 直接拒绝）；保留中文守卫文案兼容
        message = err.getvalue()
        self.assertTrue('固定网格' in message or 'invalid choice' in message)


if __name__ == '__main__':
    unittest.main()