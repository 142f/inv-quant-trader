# -*- coding: utf-8 -*-
"""W3：告警、保证金、部分成交、重试、敞口、冷却、周末/点差、指标、心跳与 doctor 测试。

全部使用 tmp_path、假 MT5 与假对象，不联网、不读写真实运行状态。
"""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from inv.告警通道 import AlertChannel, alert_from_config, configure_alert_channel, send_alert
from inv.运行指标 import MetricsRecorder, summarize_metrics
from inv.仓位风控 import RiskPolicy, RiskState
from inv.执行状态库 import ExecutionStateStore, order_fill_fields
from inv.实盘适配 import MT5Adapter, LiveRunner, is_retryable_retcode
from inv.domain.models import Signal, SignalType
from inv.domain.settings import StrategySettings

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / 'config' / '公开运行配置.json'
INFO = SimpleNamespace(
    trade_tick_size=.01, volume_min=.01, volume_max=10000, volume_step=.01,
    trade_contract_size=1, point=.01, digits=2, trade_tick_value=.01,
    trade_stops_level=0, trade_freeze_level=0, filling_mode=1,
)


def rates(now, n=200, price=100.0):
    dtype = [('time', 'i8'), ('open', 'f8'), ('high', 'f8'), ('low', 'f8'),
             ('close', 'f8'), ('spread', 'i4'), ('tick_volume', 'i4')]
    return np.array([(now - (n - i) * 86400, price, price + 1, price - 1, price, 1, 10)
                     for i in range(n)], dtype=dtype)


def make_module(now, *, equity=5000.0, margin=0.0, margin_level=None, positions=(), orders=(),
                sent=None, order_result=None, history_deals=(), history_orders=(),
                history_deals_none=False, history_orders_none=False):
    sent = [] if sent is None else sent

    def order_send(request):
        sent.append(request)
        if order_result is not None:
            return order_result(request) if callable(order_result) else order_result
        return SimpleNamespace(retcode=10009, order=len(sent), comment='完成', volume=request['volume'],
                               price=request.get('price', 100.0))

    account = SimpleNamespace(equity=equity, margin=margin, currency='USD', margin_mode=2)
    if margin_level is not None:
        account.margin_level = margin_level
    return SimpleNamespace(
        account_info=lambda: account,
        symbol_info=lambda symbol: INFO,
        symbol_info_tick=lambda symbol: SimpleNamespace(bid=100.0, ask=100.01, time=now),
        positions_get=lambda: tuple(positions),
        orders_get=lambda: tuple(orders),
        order_check=lambda request: SimpleNamespace(retcode=0),
        order_send=order_send,
        history_deals_get=lambda a, b: None if history_deals_none else tuple(history_deals),
        history_orders_get=lambda a, b: None if history_orders_none else tuple(history_orders),
        copy_rates_from_pos=lambda symbol, tf, start, count: rates(now),
        order_calc_margin=lambda side, symbol, volume, price: volume * price / 10,
        TIMEFRAME_D1=1440, TIMEFRAME_H4=16388,
    )


def strategy(signals=()):
    return SimpleNamespace(
        family='trend', state=SimpleNamespace(position=0.0),
        _calc_atr=lambda *args: None,
        compute_signals=lambda bars, i, settings: list(signals),
    )


def buy_signal(confidence=1.0, price=100.0, stop=95.0):
    return Signal(timestamp=datetime.now(), symbol='TEST', signal_type=SignalType.BUY,
                  price=price, stop_loss=stop, take_profit=110.0, confidence=confidence)


def make_runner(directory, module=None, policy=None, signals=(), metrics=None, alerts=None,
                allocation=1.0, timeframe='D1', now=None):
    now = now or int(time.time())
    module = module or make_module(now)
    store = ExecutionStateStore(Path(directory) / '状态.json')
    adapter = MT5Adapter(module, store, enabled=True)
    runner = LiveRunner(
        module, adapter, strategy(signals), StrategySettings('TEST', 42),
        timeframe=timeframe, policy=policy or RiskPolicy(), allocation=allocation,
        metrics=metrics,
        alert_sender=(lambda *args, **kwargs: alerts.append(args)) if alerts is not None else None,
    )
    return runner, adapter, store


class AlertChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        configure_alert_channel(None)

    def test_local_file_dedup_and_failed_webhook_does_not_raise(self):
        channel = AlertChannel(state_dir=self.dir, webhooks=['http://127.0.0.1:9'],
                               dedup_window=100, stdout=False)
        first = channel.send('P0', '标题', '内容', {'order': 1}, key='same')
        second = channel.send('P0', '标题', '内容', {'order': 1}, key='same')
        self.assertTrue(first['local_ok'])
        self.assertFalse(first['webhook_ok'][0])
        self.assertFalse(second['sent'])
        lines = (self.dir / '告警' / '告警记录.jsonl').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(event['title'], '标题')
        self.assertIn('order', event['context'])

    def test_different_keys_are_not_deduped(self):
        channel = AlertChannel(state_dir=self.dir, dedup_window=100, stdout=False)
        channel.send('INFO', 'a', 'm', key='a')
        channel.send('INFO', 'b', 'm', key='b')
        lines = (self.dir / '告警' / '告警记录.jsonl').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 2)

    def test_env_webhook_parsing_and_alert_from_config(self):
        with patch.dict(os.environ, {
            'INV_FEISHU_WEBHOOK': 'https://example.com/a,https://example.com/b',
            'INV_ALERT_WEBHOOK': 'https://example.com/c',
        }, clear=False):
            channel = alert_from_config({'alert': {'state_dir': str(self.dir)}})
            self.assertEqual(len(channel.webhooks), 3)

    def test_global_send_alert_never_raises(self):
        configure_alert_channel(AlertChannel(state_dir=self.dir, webhooks=['bad-url'], stdout=False))
        result = send_alert('P0', 'x', 'y')
        self.assertIn('sent', result)


class RiskPolicyTests(unittest.TestCase):
    def test_config_accepts_relative_spread_cap_and_legacy_points(self):
        import 交易运行

        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        policy, max_spread_pct = 交易运行.risk_settings(config)
        self.assertEqual(policy.min_margin_level, 200.0)
        self.assertEqual(policy.max_consecutive_losses, 4)
        self.assertEqual(policy.cooldown_bars, 6)
        self.assertTrue(policy.weekend_flat)
        self.assertEqual(policy.max_spread_points, 0.0)
        self.assertAlmostEqual(max_spread_pct, 0.0005)
        self.assertEqual(policy.max_margin_usage, 1.0)
        self.assertEqual(policy.margin_buffer_ratio, 0.2)

        legacy_policy, legacy_pct = 交易运行.risk_settings({'risk': {'max_spread_points': 3000}})
        self.assertEqual(legacy_policy.max_spread_points, 3000)
        self.assertEqual(legacy_pct, 0.0)

    def test_invalid_relative_spread_cap_rejected(self):
        import 交易运行

        for value in (-0.1, 1.1, 'bad', float('nan')):
            with self.assertRaises(ValueError):
                交易运行.risk_settings({'risk': {'max_spread_pct': value}})

    def test_invalid_new_risk_values_rejected(self):
        for kwargs in (
            {'min_margin_level': -1},
            {'margin_buffer_ratio': 1.0},
            {'max_consecutive_losses': -1},
            {'cooldown_bars': -1},
            {'weekend_cutoff_hour': 24},
            {'max_spread_points': -0.1},
        ):
            with self.assertRaises(ValueError):
                RiskPolicy(**kwargs)

    def test_consecutive_loss_cooldown_and_win_reset(self):
        policy = RiskPolicy(max_consecutive_losses=2, cooldown_bars=3)
        state = RiskState(100, 100)
        state.record_trade_result(-10, 1000, policy)
        self.assertEqual(state.consecutive_losses, 1)
        self.assertFalse(state.is_cooldown_active(bar_time=1000))
        triggered = state.record_trade_result(
            -20, 1001, policy, bar_index=1000, bar_interval_seconds=86400,
        )
        self.assertTrue(triggered)
        self.assertEqual(state.consecutive_losses, 2)
        self.assertEqual(state.cooldown_until_bar, 1000 + 3 * 86400)
        self.assertTrue(state.is_cooldown_active(bar_time=1001))
        state.record_trade_result(5, 2000, policy, bar_index=2000, bar_interval_seconds=86400)
        self.assertEqual(state.consecutive_losses, 0)


class MarginAndExposureTests(unittest.TestCase):
    def test_missing_margin_level_uses_equity_margin_and_zero_is_infinite(self):
        account = SimpleNamespace(equity=5000, margin=1000, margin_level=None)
        self.assertAlmostEqual(LiveRunner.margin_level(account), 500.0)
        account.margin = 0
        self.assertEqual(LiveRunner.margin_level(account), float('inf'))

    def test_effective_margin_usage_applies_buffer(self):
        runner = object.__new__(LiveRunner)
        runner.policy = RiskPolicy(max_margin_usage=1.0, margin_buffer_ratio=.2)
        self.assertAlmostEqual(runner._effective_margin_usage(), .8)
        runner.policy = SimpleNamespace(max_margin_usage=1.0)
        self.assertAlmostEqual(runner._effective_margin_usage(), 1.0)

    def test_low_margin_level_pauses_new_orders_and_cancels_but_does_not_close(self):
        now = int(time.time())
        sent = []
        module = make_module(now, equity=5000, margin=3000, sent=sent)
        alerts = []
        with tempfile.TemporaryDirectory() as directory:
            runner, _, _ = make_runner(
                directory, module=module,
                policy=RiskPolicy(min_margin_level=200), alerts=alerts,
            )
            result = runner.cycle()
        self.assertEqual(result['status'], '保证金保护')
        self.assertIn('保证金维持率', result['reason'])
        self.assertEqual(sent, [])
        self.assertTrue(any(item[1] == '保证金不足' for item in alerts))

    def test_gross_uses_all_positions_and_orders(self):
        now = int(time.time())
        pos = SimpleNamespace(symbol='BTC', volume=2.0)
        order = SimpleNamespace(symbol='BTC', volume_current=1.0)
        module = make_module(now, positions=[pos], orders=[order])
        runner = object.__new__(LiveRunner)
        runner.mt5 = module
        tick = SimpleNamespace(ask=100.0)
        gross = runner._gross_notional([pos], [order], tick)
        self.assertAlmostEqual(gross, 300.03, places=6)

    def test_portfolio_sizer_uses_full_account_equity_and_gross(self):
        from inv.domain.models import SymbolSpec
        spec = SymbolSpec('TEST', .01, .01, 100, .01, contract_size=1, point=.01, digits=2,
                          tick_value=.01, tick_size=.01, stops_level=0, freeze_level=0)
        signal = buy_signal()
        sizer = __import__('inv.仓位风控', fromlist=['PositionSizer']).PositionSizer(
            RiskPolicy(max_portfolio_exposure=5, max_leverage=5, max_margin_usage=1))
        volume = sizer.size(
            signal, 100.0, 2500.0, spec, gross_notional=0, peak=2500,
            portfolio_notional=10000.0, portfolio_equity=5000.0,
        )
        # 全账户 gross 已占 10000，组合预算 25000，仍有空间；关键是使用 5000 而非 2500。
        self.assertGreater(volume, 0)

    def test_per_order_gross_is_recomputed_for_each_signal(self):
        now = int(time.time())
        sent = []
        module = make_module(now, sent=sent)
        with tempfile.TemporaryDirectory() as directory:
            runner, _, _ = make_runner(
                directory, module=module, signals=[buy_signal(), buy_signal()],
                policy=RiskPolicy(),
            )
            calls = 0
            original = runner._gross_notional

            def wrapped(positions, orders, tick):
                nonlocal calls
                calls += 1
                return original(positions, orders, tick)

            runner._gross_notional = wrapped
            result = runner.cycle()
        self.assertEqual(result['status'], '周期完成')
        self.assertEqual(len(sent), 2)
        self.assertGreaterEqual(calls, 3)


class FillRetryTests(unittest.TestCase):
    def test_partial_fill_fields_and_journal(self):
        now = int(time.time())
        result = SimpleNamespace(
            retcode=10010, order=77, comment='部分成交', volume=.05, price=100.02,
        )
        fields = order_fill_fields({'volume': .1}, result)
        self.assertEqual(fields['filled_volume'], .05)
        self.assertEqual(fields['remaining_volume'], .05)
        self.assertEqual(fields['avg_price'], 100.02)

        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(make_module(now, order_result=result), store, enabled=True)
            adapter.service.set_live_permission('策略', True)
            out = adapter.submit('key', {'action': 1, 'volume': .1, 'symbol': 'TEST'}, '策略')
            self.assertEqual(out.retcode, 10010)
            row = adapter.commands['key']
            self.assertEqual(row['status'], 'partial')
            self.assertEqual(row['filled_volume'], .05)
            self.assertEqual(row['remaining_volume'], .05)
            journal = store.get('execution_journal')
            self.assertTrue(any(item.get('filled_volume') == .05 for item in journal.values()))

    def test_retryable_reject_retries_once(self):
        now = int(time.time())
        calls = []

        def order_send(request):
            calls.append(request)
            if len(calls) == 1:
                return SimpleNamespace(retcode=10004, order=0, comment='重新报价')
            return SimpleNamespace(retcode=10009, order=9, comment='完成', volume=request['volume'])

        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(make_module(now, order_result=order_send), store,
                                enabled=True, retry_sleep=0)
            adapter.service.set_live_permission('策略', True)
            with patch('inv.实盘适配.send_alert'):
                result = adapter.submit('key', {'action': 1, 'volume': .1}, '策略')
            self.assertEqual(result.retcode, 10009)
            self.assertEqual(len(calls), 2)

    def test_permanent_reject_does_not_retry(self):
        now = int(time.time())
        calls = []
        module = make_module(now, sent=calls, order_result=SimpleNamespace(
            retcode=10014, order=0, comment='无效手数'))
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            adapter = MT5Adapter(module, store, enabled=True)
            adapter.service.set_live_permission('策略', True)
            with patch('inv.实盘适配.send_alert') as alert:
                result = adapter.submit('key', {'action': 1, 'volume': .1}, '策略')
            self.assertEqual(result.retcode, 10014)
            self.assertEqual(len(calls), 1)
            self.assertEqual(adapter.commands['key']['status'], 'rejected')
            alert.assert_called_once()

    def test_unknown_timeout_is_not_auto_retried(self):
        self.assertFalse(is_retryable_retcode(-1))
        self.assertFalse(is_retryable_retcode(10012))
        self.assertTrue(is_retryable_retcode(10004))


class CooldownWeekendSpreadTests(unittest.TestCase):
    def setUp(self):
        self.now = int(datetime(2026, 1, 2, 21, 0, tzinfo=timezone.utc).timestamp())

    def test_weekend_block_only_when_enabled_and_after_cutoff(self):
        runner = object.__new__(LiveRunner)
        runner.risk = RiskState(100, 100)
        info = SimpleNamespace(point=.01)
        tick = SimpleNamespace(time=self.now, bid=100, ask=100.01)
        policy = RiskPolicy(weekend_flat=True, weekend_cutoff_hour=20)
        runner.policy = policy
        self.assertIn('周末保护', runner._new_order_block_reason(tick, info, self.now))

        before = self.now - 2 * 3600
        tick.time = before
        self.assertIsNone(runner._new_order_block_reason(tick, info, before))

        runner.policy = RiskPolicy(weekend_flat=False)
        tick.time = self.now
        self.assertIsNone(runner._new_order_block_reason(tick, info, self.now))

    def test_spread_block(self):
        runner = object.__new__(LiveRunner)
        runner.risk = RiskState(100, 100)
        runner.policy = RiskPolicy(max_spread_points=2)
        info = SimpleNamespace(point=.01)
        tick = SimpleNamespace(time=self.now, bid=100.0, ask=100.05)
        reason = runner._new_order_block_reason(tick, info, self.now)
        self.assertIn('点差', reason)

    def test_relative_spread_cap_uses_price_scale(self):
        runner = object.__new__(LiveRunner)
        runner.risk = RiskState(100, 100)
        runner.policy = RiskPolicy()
        runner.max_spread_pct = 0.0005
        info = SimpleNamespace(point=.01)
        normal = SimpleNamespace(time=self.now, bid=51000.0, ask=51006.4)
        self.assertIsNone(runner._new_order_block_reason(normal, info, self.now))
        wide = SimpleNamespace(time=self.now, bid=51000.0, ask=51040.0)
        reason = runner._new_order_block_reason(wide, info, self.now)
        self.assertIn('点差', reason)
        self.assertIn('%', reason)

    def test_cooldown_block_reason(self):
        runner = object.__new__(LiveRunner)
        runner.policy = RiskPolicy()
        runner.risk = RiskState(100, 100, cooldown_until_bar=1000 + 3 * 86400)
        reason = runner._new_order_block_reason(
            SimpleNamespace(time=self.now, bid=100, ask=100.01),
            SimpleNamespace(point=.01), 1001)
        self.assertIn('连亏冷却', reason)

    def test_closed_trade_updates_and_persists_consecutive_loss(self):
        now = int(time.time())
        deal = SimpleNamespace(ticket=1, magic=42, entry=1, profit=-12.5,
                               commission=-.5, swap=0, time=now)
        module = make_module(now, history_deals=[deal])
        with tempfile.TemporaryDirectory() as directory:
            runner, _, store = make_runner(
                directory, module=module,
                policy=RiskPolicy(max_consecutive_losses=1, cooldown_bars=2),
                timeframe='D1',
            )
            runner.risk = RiskState(5000.0, 5000.0)
            runner._sync_closed_trades(now)
            self.assertEqual(runner.risk.consecutive_losses, 1)
            self.assertGreater(runner.risk.cooldown_until_bar, now)
            runner._persist()
            saved = store.get('risk:42:TEST')
            self.assertEqual(saved['consecutive_losses'], 1)
            self.assertIn(1, store.get('processed_deals:42:TEST'))


class MetricsTests(unittest.TestCase):
    def test_record_and_summarize(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = MetricsRecorder(directory)
            recorder.record_order_result(
                '成交', symbol='TEST', strategy='s', expected_price=100, fill_price=100.02,
                slippage=.02, latency_ms=12.5, requested_volume=.1, filled_volume=.1,
                equity=5000, margin=100, margin_level=5000,
            )
            recorder.record_order_result(
                '拒单', symbol='TEST', strategy='s', reject_reason='invalid volume',
                latency_ms=8, requested_volume=.1,
            )
            summary = summarize_metrics(directory)
            self.assertEqual(summary['fills'], 1)
            self.assertEqual(summary['rejects'], 1)
            self.assertAlmostEqual(summary['reject_rate'], .5)
            self.assertAlmostEqual(summary['avg_slippage'], .02)
            self.assertAlmostEqual(summary['p95_latency_ms'], 12.5)
            self.assertEqual(summary['latest_equity'], 5000)
            self.assertTrue((Path(directory) / '权益曲线.jsonl').exists())

    def test_summarize_empty_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = summarize_metrics(directory)
            self.assertEqual(summary['events'], 0)
            self.assertEqual(summary['reject_rate'], 0.0)


class MonitorAndDoctorTests(unittest.TestCase):
    def _load_monitor(self):
        spec = importlib.util.spec_from_file_location(
            '常驻监控测试模块', ROOT / 'scripts' / '常驻监控.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_heartbeat_written_and_failure_alerted(self):
        monitor = self._load_monitor()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            env = {**os.environ, 'MT5_LOGIN': 'x', 'MT5_PASSWORD': 'x', 'MT5_SERVER': 'x'}
            fake_record = {
                'combo': 'BTC:trend', 'symbol': 'BTC', 'family': 'trend',
                'timeframe': 'H4', 'time': '2026-01-01 00:00:00',
                'returncode': 1, 'status': '失败', 'payload': {}, 'error': 'boom',
                'elapsed': 1, 'attempts': 1,
            }
            with patch.dict(os.environ, env), \
                    patch.object(monitor, 'STATUS_DIR', base), \
                    patch.object(monitor, 'STATUS_PATH', base / '状态.json'), \
                    patch.object(monitor, 'HEARTBEAT_PATH', base / '心跳.json'), \
                    patch.object(monitor, 'JOURNAL_PATH', base / '监控记录.jsonl'), \
                    patch.object(monitor, 'PID_PATH', base / '监控进程.pid'), \
                    patch.object(monitor, 'run_combo', return_value=fake_record), \
                    patch.object(monitor, 'send_alert') as alert:
                code = monitor.main(['--once', '--interval', '5', '--symbols', 'BTC',
                                     '--families', 'trend', '--failure-threshold', '1'])
            self.assertEqual(code, 0)
            heartbeat = json.loads((base / '心跳.json').read_text(encoding='utf-8'))
            self.assertEqual(heartbeat['consecutive_failures'], 1)
            self.assertEqual(heartbeat['round'], 1)
            self.assertTrue(alert.called)

    def test_run_combo_forwards_config_to_trade_entry(self):
        monitor = self._load_monitor()
        completed = SimpleNamespace(returncode=0, stdout='{"status": "完成"}\n', stderr='')
        with patch.object(monitor.subprocess, 'run', return_value=completed) as run:
            record = monitor.run_combo(
                'py', 'BTC', 'breakout', 'H4',
                config='reports/v0.1对照回测/config_breakout_no_tp.json', max_retries=0,
            )
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[-2:], ['--config', 'reports/v0.1对照回测/config_breakout_no_tp.json'])
        self.assertIn('--bypass-acceptance', cmd)
        self.assertEqual(record['status'], '完成')
        self.assertEqual(record['error'], '')

    def test_alert_test_and_metrics_cli(self):
        monitor = self._load_monitor()
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(monitor, 'send_alert', return_value={'sent': True}) as alert:
                self.assertEqual(monitor.main(['--alert-test']), 0)
            alert.assert_called_once()
            self.assertEqual(monitor.main(['--metrics', '--metrics-dir', directory]), 0)

    def test_doctor_new_checks_with_tmp_root(self):
        from inv import doctor
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / '运行状态'
            (runtime / '常驻监控').mkdir(parents=True)
            (runtime / '账户_x_执行状态.json').write_text(json.dumps({
                'pending_commands': {'a': {'status': 'unknown'}}
            }), encoding='utf-8')
            (runtime / '坏文件.json').write_text('{broken', encoding='utf-8')
            old = time.time() - 200
            (runtime / '常驻监控' / '心跳.json').write_text(json.dumps({
                'timestamp': old, 'pid': 1, 'round': 1,
            }), encoding='utf-8')
            env = {key: '' for key in ('MT5_LOGIN', 'MT5_PASSWORD', 'MT5_SERVER')}
            with patch.dict(os.environ, env, clear=False):
                checks = doctor.run_checks(root)
            names = {item for _, item, _ in checks}
            self.assertIn('MT5 环境变量', names)
            self.assertIn('运行状态 JSON', names)
            self.assertIn('未知待对账订单', names)
            self.assertIn('常驻监控心跳', names)
            self.assertIn('告警通道', names)
            levels = {item: level for level, item, _ in checks}
            self.assertEqual(levels['未知待对账订单'], 'WARN')
            self.assertEqual(levels['常驻监控心跳'], 'WARN')
            self.assertEqual(levels['MT5 环境变量'], 'WARN')
            self.assertEqual(levels['告警通道'], 'WARN')

    def test_doctor_fresh_heartbeat_and_webhook(self):
        from inv import doctor
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            heartbeat = root / '运行状态' / '常驻监控'
            heartbeat.mkdir(parents=True)
            (heartbeat / '心跳.json').write_text(json.dumps({'timestamp': time.time()}), encoding='utf-8')
            with patch.dict(os.environ, {'INV_FEISHU_WEBHOOK': 'https://example.com/hook'}):
                checks = doctor.run_checks(root)
            levels = {item: level for level, item, _ in checks}
            self.assertEqual(levels['常驻监控心跳'], 'PASS')
            self.assertEqual(levels['告警通道'], 'PASS')


class UnknownOrderTests(unittest.TestCase):
    def test_reconcile_block_alert_and_wait(self):
        now = int(time.time())
        module = make_module(now, history_orders_none=True)
        alerts = []
        with tempfile.TemporaryDirectory() as directory:
            store = ExecutionStateStore(Path(directory) / '状态.json')
            store.set('pending_commands', {
                'key': {'status': 'unknown', 'request': {'magic': 42}, 'strategy_id': 'TEST',
                        'token': 'token', 'time': now}
            })
            store.flush()
            adapter = MT5Adapter(module, store, enabled=True)
            runner = LiveRunner(
                module, adapter, strategy(), StrategySettings('TEST', 42),
                policy=RiskPolicy(),
                alert_sender=lambda *args, **kwargs: alerts.append(args),
            )
            result = runner.cycle()
            self.assertEqual(result['status'], '等待订单对账')
            self.assertTrue(any(item[1] == '订单对账阻断' for item in alerts))


if __name__ == '__main__':
    unittest.main()
