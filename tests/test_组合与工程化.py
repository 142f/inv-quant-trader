"""W4 工程化契约测试：组合回放口径、HTML 可复现元数据、研究基准输入边界。

全部使用合成 Bar 与内存 history，不依赖真实行情文件；组合回放用脚本化会话桩
（``_ScriptedSession``）确定性地验证权重、共享保证金、强平计数与旧签名兼容，
不验证具体策略收益。
"""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from inv.domain.models import Bar, SymbolSpec
from inv.pipeline.html_report import render_pipeline_html_report
from inv.研究基准 import benchmarks
from inv.仓位风控 import RiskPolicy
from inv.组合验证 import DEFAULT_CONFIG_PATH, portfolio_replay


def _costs():
    """零成本参数，避免合成行情下的费用干扰资金桶断言。"""
    return {
        "commission_pct": 0.0,
        "slippage_pct": 0.0,
        "spread_pct": 0.0,
        "funding_daily": 0.0,
    }


def _spec(asset):
    return SymbolSpec(
        asset, 0.01, 0.01, 10000.0, 0.01,
        contract_size=1.0, tick_size=0.01, tick_value=0.01,
    )


def _bars(n=3, start=0, price=100.0):
    """生成时间戳严格递增、OHLC 合法的合成 K 线。"""
    bars = []
    for i in range(n):
        close = price * (1.0 + 0.001 * i)
        bars.append(Bar(
            start + i * 86400,
            close / 1.001,
            close * 1.01,
            close * 0.99,
            close,
        ))
    return bars


def _selection(family="regime_adaptive"):
    return {
        "timeframe": "D1",
        "family": family,
        "params": {"entry": 1.5, "stop": 3.0},
    }


class _ScriptedSession:
    """按每根 K 线脚本返回权益与名义敞口的最小会话桩。

    script 为 ``(value, gross)`` 序列，每处理一根 bar 消费一项；未提供时保持
    初始权益、零敞口。``close`` 记录强平/平仓调用并清空敞口，便于断言组合强平。
    """

    def __init__(self, engine, strategy, settings, spec, warmup=0, script=None):
        self.engine = engine
        self.strategy = strategy
        self.settings = settings
        self.spec = spec
        self.warmup = warmup
        self.bars = []
        self.positions = []
        self.pending = []
        self.risk = SimpleNamespace(halted=False, reason="")
        self.close_calls = []
        self.liquidations = 0
        self._script = list(script or [])
        self._value = float(engine.initial_equity)
        self._gross = 0.0

    def on_bar(self, bar):
        self.bars.append(bar)
        if self._script:
            self._value, self._gross = self._script.pop(0)

    def value(self, price):
        return self._value

    def gross(self, price):
        return self._gross

    def close(self, position, price, timestamp, reason):
        self.close_calls.append((price, reason))
        self._gross = 0.0
        self.positions = []

    def result(self):
        return SimpleNamespace(
            trades=[],
            diagnostics={
                "final_equity": self._value,
                "liquidation_count": self.liquidations,
            },
        )


def _run_replay(selections, *, history=None, scripts=None, created_engines=None, **kwargs):
    """以桩替换策略构造与会话，执行一次组合回放；返回结果字典。"""
    if history is None:
        history = {}
        for asset, choice in selections.items():
            history[(asset, choice["timeframe"])] = (_bars(), {})

    def _session_factory(engine, strategy, settings, spec, warmup=0):
        if created_engines is not None:
            created_engines.append(engine)
        return _ScriptedSession(
            engine, strategy, settings, spec, warmup=warmup,
            script=(scripts or {}).get(settings.symbol),
        )

    with patch("inv.组合验证.AdaptiveStrategy", lambda *a, **k: object()), \
            patch("inv.组合验证.causal_features", lambda bars: {}), \
            patch("inv.组合验证.TradingSession", side_effect=_session_factory):
        return portfolio_replay(
            history,
            selections,
            start_time=0,
            end_time=10**12,
            spec_factory=_spec,
            cost_factory=lambda asset: _costs(),
            **kwargs,
        )


class PortfolioWeightsTests(unittest.TestCase):
    def test_weights_from_config_and_budgets(self):
        """config.portfolio_weights 生效，资产预算=初始权益×权重。"""
        selections = {"BTC": _selection(), "XAU": _selection()}
        config = {
            "symbols": {"BTC": "BTCUSDm", "XAU": "XAUUSDm"},
            "portfolio_weights": {"BTC": 0.6, "XAU": 0.4},
        }
        result = _run_replay(
            selections, config=config, initial_equity=5000.0,
        )

        self.assertEqual(result["weights"], {"BTC": 0.6, "XAU": 0.4})
        self.assertEqual(result["asset_budget"], {"BTC": 3000.0, "XAU": 2000.0})
        self.assertEqual(result["budget_per_asset"], result["asset_budget"])
        self.assertAlmostEqual(result["cash_weight"], 0.0)
        # 桩会话权益保持各自预算，组合期末权益=初始权益。
        self.assertAlmostEqual(result["final_equity"], 5000.0)

    def test_explicit_weights_take_priority_and_unallocated_is_cash(self):
        """显式 weights 优先于 config；未分配部分保留为现金。"""
        selections = {"BTC": _selection(), "XAU": _selection()}
        config = {
            "symbols": {"BTC": "BTCUSDm", "XAU": "XAUUSDm"},
            "portfolio_weights": {"BTC": 0.5, "XAU": 0.5},
        }
        result = _run_replay(
            selections,
            config=config,
            weights={"BTC": 0.7, "XAU": 0.2},
            initial_equity=5000.0,
        )

        self.assertEqual(result["weights"], {"BTC": 0.7, "XAU": 0.2})
        self.assertEqual(result["asset_budget"], {"BTC": 3500.0, "XAU": 1000.0})
        self.assertAlmostEqual(result["cash_weight"], 0.1)
        # 闲置现金 500 + 两个会话期末权益 3500/1000 = 5000。
        self.assertAlmostEqual(result["final_equity"], 5000.0)

    def test_equal_weight_fallback_when_config_has_no_weights(self):
        """config 无 portfolio_weights 时，按入选且通过白名单的资产等权。"""
        selections = {"BTC": _selection(), "ETH": _selection()}
        config = {"symbols": {"BTC": "BTCUSDm", "ETH": "ETHUSDm"}}

        result = _run_replay(selections, config=config)

        self.assertEqual(result["weights"], {"BTC": 0.5, "ETH": 0.5})
        self.assertEqual(result["asset_budget"], {"BTC": 2500.0, "ETH": 2500.0})

    def test_default_public_config_weights_and_eth_filtered(self):
        """不传 config/weights 时默认读取公开配置：BTC/XAU 0.5/0.5，ETH 被白名单过滤。"""
        selections = {
            "BTC": _selection(),
            "XAU": _selection(),
            "ETH": _selection(),
        }
        result = _run_replay(selections)

        public = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(result["weights"], public["portfolio_weights"])
        self.assertEqual(set(result["asset_budget"]), {"BTC", "XAU"})
        self.assertNotIn("ETH", result["asset_budget"])
        self.assertAlmostEqual(result["asset_budget"]["BTC"], 2500.0)
        self.assertAlmostEqual(result["asset_budget"]["XAU"], 2500.0)

    def test_invalid_weights_rejected(self):
        """越界、非数值与权重和超 1 均应快速失败。"""
        selections = {"BTC": _selection()}
        with self.assertRaises(ValueError):
            _run_replay(selections, weights={"BTC": 1.2})
        with self.assertRaises(ValueError):
            _run_replay(selections, weights={"BTC": 0.6, "XAU": 0.6})
        with self.assertRaises(ValueError):
            _run_replay(selections, weights={"BTC": "half"})

    def test_old_signature_compatible_and_result_keys_complete(self):
        """仅传历史必填参数也能运行；旧键保留且新增字段齐全，policy 默认为 RiskPolicy。"""
        selections = {"BTC": _selection(), "XAU": _selection()}
        result = _run_replay(selections)

        required_old = {
            "initial_equity", "final_equity", "total_return", "metrics",
            "liquidation_count", "max_gross_leverage", "risk_halted",
            "asset_budget", "selected", "daily_equity", "method",
        }
        required_new = {
            "weights", "budget_per_asset", "cash_weight",
            "shared_margin_peak", "shared_margin_notional_peak",
            "portfolio_liquidation_count", "portfolio_events", "policy",
        }
        self.assertTrue(required_old.issubset(result.keys()))
        self.assertTrue(required_new.issubset(result.keys()))
        self.assertEqual(result["initial_equity"], 5000.0)
        self.assertIn("权重", result["method"])
        self.assertEqual(result["policy"]["max_leverage"], RiskPolicy().max_leverage)
        # 旧标量 asset_budget=initial/3 已改为每资产 dict，且不再是浮点数。
        self.assertIsInstance(result["asset_budget"], dict)

    def test_shared_margin_breach_forces_portfolio_liquidation(self):
        """共享保证金低于 maintenance_margin 时全组合停机强平并计数。"""
        selections = {"BTC": _selection()}
        policy = RiskPolicy(
            max_leverage=10.0,
            maintenance_margin=0.5,
            max_drawdown=0.9,
            max_daily_loss=0.9,
            max_portfolio_exposure=10.0,
        )
        # 第 1 根：满权益零敞口；第 2 根：权益 1000、名义 20000，
        # 近似保证金 2000，维持阈值 1000，恰好触发；第 3 根：强平后零敞口。
        scripts = {"BTC": [(5000.0, 0.0), (1000.0, 20000.0), (1000.0, 0.0)]}
        engines = []
        result = _run_replay(
            selections,
            weights={"BTC": 1.0},
            config={"symbols": {"BTC": "BTCUSDm"}},
            risk_policy=policy,
            scripts=scripts,
            created_engines=engines,
        )

        self.assertEqual(result["portfolio_liquidation_count"], 1)
        self.assertTrue(result["risk_halted"])
        self.assertEqual(len(result["portfolio_events"]), 1)
        self.assertAlmostEqual(result["shared_margin_peak"], 2.0, places=6)
        self.assertGreater(result["shared_margin_notional_peak"], 0.0)
        # 传入的组合 policy 同时下发给各会话引擎。
        self.assertTrue(engines)
        self.assertIs(engines[0].risk_policy, policy)


class HtmlReportMetadataTests(unittest.TestCase):
    def _result(self):
        return SimpleNamespace(
            metrics=SimpleNamespace(
                net_profit=10.0, sharpe_ratio=1.0, max_drawdown=0.01,
                win_rate=0.5, trade_count=1, calmar_ratio=1.0,
            ),
            equity_curve=[5000.0, 5010.0],
            trades=[],
            diagnostics={},
        )

    def test_metadata_rendered_with_truncated_hash(self):
        metadata = {
            "run_id": "run-42",
            "implementation_hash": "abcdef1234567890deadbeef",
            "seed": 42,
            "data_version": "v3",
            "git_commit": "deadbeefcafe1234",
            "generated_at": "2026-12-31 08:00 UTC",
        }
        html_out = render_pipeline_html_report(
            self._result(), strategy_name="测试", symbol="BTC",
            run_metadata=metadata,
        )

        self.assertIn("run-42", html_out)
        self.assertIn("abcdef123456", html_out)
        self.assertNotIn("abcdef1234567890deadbeef", html_out)
        self.assertIn("42", html_out)
        self.assertIn("v3", html_out)
        self.assertIn("deadbeefcafe1234", html_out)
        self.assertIn("2026-12-31 08:00 UTC", html_out)
        self.assertIn("可复现元数据", html_out)

    def test_metadata_is_html_escaped(self):
        xss = '<script>alert("xss")</script>&'
        html_out = render_pipeline_html_report(
            self._result(), strategy_name="测试", symbol="BTC",
            run_metadata={"run_id": xss, "git_commit": xss},
        )
        self.assertNotIn("<script>alert", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)", html_out)

    def test_none_metadata_keeps_legacy_output(self):
        html_out = render_pipeline_html_report(
            self._result(), strategy_name="测试", symbol="BTC",
        )
        self.assertNotIn("可复现元数据", html_out)

        # 空结果兜底页也应支持元数据，且缺省不报错。
        fallback = render_pipeline_html_report(None, strategy_name="空", symbol="XAU")
        self.assertNotIn("可复现元数据", fallback)
        fallback_with_meta = render_pipeline_html_report(
            None, strategy_name="空", symbol="XAU",
            run_metadata={"run_id": "r1"},
        )
        self.assertIn("r1", fallback_with_meta)


class ResearchBenchmarksTests(unittest.TestCase):
    def setUp(self):
        self.spec = SymbolSpec(
            "TEST", 0.01, 0.01, 10000.0, 0.01,
            contract_size=1.0, tick_size=0.01, tick_value=0.01,
        )
        self.cost = {
            "commission_pct": 0.0, "slippage_pct": 0.0,
            "spread_pct": 0.0, "funding_daily": 0.0,
        }

    def test_zero_range_returns_three_benchmarks_at_initial_equity(self):
        """空区间（零输入）不抛异常，三个基准均为初始权益。"""
        out = benchmarks([], 0, 0, self.spec, self.cost)
        self.assertEqual(set(out), {"cash", "buy_hold", "equal_risk"})
        for name, row in out.items():
            self.assertAlmostEqual(row["final_equity"], 5000.0)
            self.assertEqual(row["total_return"], 0.0)

    def test_cash_benchmark_never_trades_on_normal_bars(self):
        """正常震荡输入下现金基准始终保持初始权益（无成交、无费用）。"""
        bars = []
        price = 100.0
        for i in range(40):
            close = price * (1.0 + 0.01 * ((i % 5) - 2) / 2)
            bars.append(Bar(
                i * 86400, price,
                max(price, close) * 1.001,
                min(price, close) * 0.999,
                close,
            ))
            price = close
        out = benchmarks(bars, 0, len(bars), self.spec, self.cost)
        self.assertAlmostEqual(out["cash"]["final_equity"], 5000.0)
        for name in ("buy_hold", "equal_risk"):
            self.assertTrue(
                isinstance(out[name]["final_equity"], float)
                and out[name]["final_equity"] > 0
            )

    def test_monotonic_uptrend_buy_hold_outperforms_cash(self):
        """单调上涨输入下买入持有获得正收益。"""
        bars = []
        price = 100.0
        for i in range(40):
            open_ = price
            close = open_ * 1.01
            bars.append(Bar(
                i * 86400, open_, close * 1.001, open_ * 0.999, close,
            ))
            price = close
        out = benchmarks(bars, 0, len(bars), self.spec, self.cost)

        self.assertGreater(out["buy_hold"]["total_return"], 0.0)
        self.assertGreater(out["buy_hold"]["final_equity"], 5000.0)
        self.assertAlmostEqual(out["cash"]["final_equity"], 5000.0)


if __name__ == "__main__":
    unittest.main()
