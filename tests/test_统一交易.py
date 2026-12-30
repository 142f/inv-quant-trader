"""共享账本、风险约束及因果特征的契约测试。"""
import unittest
from dataclasses import replace
from inv.backtest.engine import BacktestEngine
from inv.domain.models import Bar, SymbolSpec, Signal, SignalType
from inv.domain.settings import StrategySettings
from inv.strategy.breakout import BreakoutStrategy
from inv.strategy.turtle import DonchianTurtleStrategy, donchian_features
from inv.仓位风控 import RiskPolicy, PositionSizer, RiskState
from inv.交易会话 import TradingSession
from test_交易正确性 import Scripted


def sample(n=300):
    import random
    rng = random.Random(42)
    bars, price = [], 100.
    for i in range(n):
        close = price*(1+rng.gauss(0,.01))
        bars.append(Bar(i*86400,price,max(price,close)*1.01,min(price,close)*.99,close))
        price = close
    return bars


class UnifiedTests(unittest.TestCase):
    def test_daily_loss_includes_overnight_gap_and_stays_halted(self):
        risk=RiskState(5000,5000)
        policy=RiskPolicy()
        self.assertTrue(risk.assess(5000,0,policy))
        self.assertFalse(risk.assess(4700,86400,policy))
        self.assertFalse(risk.assess(4900,86401,policy))
        self.assertTrue(risk.assess(4900,172800,policy))
    def test_breakout_default_does_not_buy_flat_market(self):
        bars = [Bar(i,100,101,99,100) for i in range(40)]
        signals = BreakoutStrategy('b','TEST').compute_signals(bars,39,StrategySettings('TEST',1))
        self.assertTrue(all(s.signal_type==SignalType.HOLD for s in signals))

    def test_features_and_signals_are_causal(self):
        # v0.1 主干以海龟唐奇安特征承载因果特征契约测试
        bars = sample()
        original = donchian_features(bars)
        changed = donchian_features(bars[:200]+[replace(b,close=b.close*100,high=b.high*100) for b in bars[200:]])
        self.assertEqual(original[:200],changed[:200])
        online = donchian_features(bars[:200])
        self.assertEqual(original[:200],online)

    def test_paper_and_backtest_identical(self):
        bars = sample()
        features = donchian_features(bars)
        settings=StrategySettings('TEST',1)
        spec=SymbolSpec('TEST',.01,.01,1000,.01,contract_size=1,tick_size=.01,tick_value=.01)
        engine=BacktestEngine(funding_daily=.0001,spread_pct=.001,trailing_atr=3)
        offline=engine.run(DonchianTurtleStrategy('turtle','TEST',features=features),bars,settings,spec)
        paper=TradingSession(engine,DonchianTurtleStrategy('turtle','TEST',features=features),settings,spec)
        for bar in bars: paper.on_bar(bar)
        self.assertEqual(offline,paper.result())
        self.assertAlmostEqual(offline.diagnostics['final_equity']-5000,sum(t.net_pnl for t in offline.trades),places=7)

    def test_sizing_and_invalid_parameters(self):
        spec=SymbolSpec('TEST',.01,.01,1000,.01,contract_size=100,tick_size=.01,tick_value=1)
        sizer=PositionSizer(RiskPolicy())
        signal=Signal(None,'TEST',SignalType.BUY,stop_loss=99,confidence=1)
        volume=sizer.size(signal,100,5000,spec)
        self.assertLessEqual(volume*100,50)
        self.assertEqual(sizer.size(replace(signal,stop_loss=100),100,5000,spec),0)
        self.assertEqual(sizer.size(signal,100,5000,spec,gross_notional=10000),0)
        for value in (float('nan'),-1):
            with self.assertRaises(ValueError): BacktestEngine(commission_pct=value)

    def test_future_data_is_not_passed_to_strategy(self):
        class Probe(Scripted):
            def compute_signals(self,bars,current_index,settings):
                assert len(bars)==current_index+1
                return []
        BacktestEngine().run(Probe({}),sample(20),StrategySettings('TEST',1))

    def test_partial_fill_and_minimum_lot(self):
        settings=StrategySettings('TEST',1)
        spec=SymbolSpec('TEST',.01,1,100,1,contract_size=1,tick_size=.01,tick_value=.01)
        signals={0:[dict(signal_type=SignalType.BUY,volume=1,stop_loss=90)]}
        result=BacktestEngine(partial_fill_ratio=.5).run(Scripted(signals),[Bar(i*86400,100,100,100,100) for i in range(3)],settings,spec)
        self.assertEqual(result.metrics.trade_count,0)

    def test_paper_checkpoint_resumes_exactly(self):
        import json
        bars=sample()
        features=donchian_features(bars)
        engine=BacktestEngine(funding_daily=.0005)
        settings=StrategySettings('TEST',42)
        def strategy(): return DonchianTurtleStrategy('turtle','TEST',features=features)
        uninterrupted=engine.run(strategy(),bars,settings)
        session=TradingSession(engine,strategy(),settings)
        for bar in bars[:180]: session.on_bar(bar)
        checkpoint=json.loads(json.dumps(session.checkpoint()))
        restored=TradingSession.restore(checkpoint,engine,strategy(),settings)
        for bar in bars[180:]: restored.on_bar(bar)
        self.assertEqual(uninterrupted,restored.result())

    def test_gap_liquidation_is_counted_before_stop(self):
        policy=RiskPolicy(risk_per_trade=1,max_asset_exposure=10,max_portfolio_exposure=10,max_margin_usage=1)
        engine=BacktestEngine(commission_pct=0,slippage_pct=0,risk_policy=policy)
        spec=SymbolSpec('TEST',.01,.01,10000,.01,contract_size=1,tick_size=.01,tick_value=.01)
        strategy=Scripted({0:[dict(signal_type=SignalType.BUY,stop_loss=99,confidence=1)]})
        bars=[Bar(0,100,100,100,100),Bar(86400,100,100,100,100),Bar(172800,50,50,50,50)]
        result=engine.run(strategy,bars,StrategySettings('TEST',1,risk_per_trade=1),spec)
        self.assertEqual(result.diagnostics['liquidation_count'],1)
        self.assertTrue(result.diagnostics['risk_halted'])
        self.assertLessEqual(result.diagnostics['final_equity'],0)

    def test_new_limit_cannot_take_profit_on_ambiguous_bar(self):
        signal=dict(signal_type=SignalType.BUY,price=95,stop_loss=80,take_profit=105,
                    metadata={'order_type':'limit','grid_key':'buy1','grid_levels':1})
        bars=[Bar(0,100,100,100,100),Bar(86400,100,110,90,96),Bar(172800,96,96,96,96)]
        result=BacktestEngine(commission_pct=0,slippage_pct=0).run(Scripted({0:[signal]}),bars,StrategySettings('TEST',1))
        self.assertEqual(result.trades[0].exit_time,172800)
        self.assertEqual(result.trades[0].exit_price,96)


if __name__=='__main__': unittest.main()
