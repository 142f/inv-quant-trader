"""超时、部分成交、重启及幂等状态的离线故障注入。"""
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from core.execution import ExecutionService, NativeExecutionResult
from core.domain import ExecutionMode, CommandAction, OrderCommand
from inv.domain.models import Bar
from inv.执行状态库 import ExecutionStateStore
from inv.实盘适配 import MT5Adapter
from test_risk_execution import _Broker


class RecoveryTests(unittest.TestCase):
    @staticmethod
    def historical_bars():
        return [Bar(1704067200+i*86400,100+i*.1,101+i*.1,99+i*.1,100+i*.1)
                for i in range(250)]

    def service(self,broker,store=None):
        service=ExecutionService(broker,mode=ExecutionMode.LIVE,live_enabled=True,state_repository=store)
        service.set_live_permission('策略',True)
        return service

    def test_timeout_blocks_changed_request_and_restart(self):
        broker=_Broker()
        def fail(request):
            broker.sent.append(request)
            raise TimeoutError()
        broker.order_send=fail
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'状态.json'
            service=self.service(broker,ExecutionStateStore(path))
            request=dict(action=5,symbol='TEST',price=100)
            first=service.submit_native(request,strategy_id='策略',idempotency_key='1')
            self.assertEqual(first.retcode,-1)
            restart=self.service(broker,ExecutionStateStore(path))
            restart.submit_native({**request,'price':101},strategy_id='策略',idempotency_key='2')
            restart.submit_native(request,strategy_id='策略',idempotency_key='1')
            self.assertEqual(len(broker.sent),1)
            restart.reconcile_confirmed(request,'策略',NativeExecutionResult(10009,'确认',order=7),idempotency_key='1')
            self.assertTrue(restart.submit_native(request,strategy_id='策略',idempotency_key='1').duplicate)

    def test_partial_fill_not_resent(self):
        broker=_Broker()
        def partial(request):
            broker.sent.append(request)
            return SimpleNamespace(retcode=10010,order=10,comment='部分成交')
        broker.order_send=partial
        service=self.service(broker)
        first=service.submit_native(dict(action=1),strategy_id='策略',idempotency_key='1')
        second=service.submit_native(dict(action=1),strategy_id='策略',idempotency_key='1')
        self.assertEqual(first.retcode,10010)
        self.assertTrue(second.duplicate)
        self.assertEqual(len(broker.sent),1)

    def test_distinct_command_ids_can_trade_same_price(self):
        broker=_Broker()
        service=self.service(broker)
        for key in ('first','second'):
            command=OrderCommand(key,CommandAction.PLACE_LIMIT,'策略','TEST',dict(action=5,price=100))
            self.assertTrue(service.submit(command).accepted)
        self.assertEqual(len(broker.sent),2)

    def test_corrupt_journal_does_not_silently_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'状态.json'
            path.write_text('{broken',encoding='utf-8')
            with self.assertRaises(ValueError): ExecutionStateStore(path)

    def test_unknown_still_allows_cancel(self):
        broker=_Broker()
        service=self.service(broker)
        service._record('uncertain','策略','unknown',-1,0)
        result=service.submit_native(dict(action=8,order=7),strategy_id='策略')
        self.assertEqual(result.retcode,10009)

    def test_adapter_empty_history_does_not_prove_failure(self):
        module=SimpleNamespace(positions_get=lambda:(),orders_get=lambda:(),
            history_deals_get=lambda a,b:(),history_orders_get=lambda a,b:(),
            order_check=lambda req:SimpleNamespace(retcode=0),order_send=lambda req:None)
        with tempfile.TemporaryDirectory() as directory:
            store=ExecutionStateStore(Path(directory)/'状态.json')
            adapter=MT5Adapter(module,store,enabled=True)
            adapter.service.set_live_permission('策略',True)
            adapter.submit('x',dict(action=1,magic=42,symbol='TEST'),'策略')
            self.assertFalse(adapter.reconcile())

    def test_adapter_reconcile_keeps_first_match_and_magic(self):
        first=SimpleNamespace(comment='token-a',magic=42,ticket=11)
        later=SimpleNamespace(comment='token-a',magic=42,ticket=12)
        wrong=SimpleNamespace(comment='token-b',magic=99,ticket=13)
        correct=SimpleNamespace(comment='token-b',magic=42,ticket=14)
        module=SimpleNamespace(positions_get=lambda:(first,),orders_get=lambda:(wrong,correct),
            history_deals_get=lambda a,b:(later,),history_orders_get=lambda a,b:())
        with tempfile.TemporaryDirectory() as directory:
            store=ExecutionStateStore(Path(directory)/'状态.json')
            store.set('pending_commands',{
                key:dict(status='unknown',request={'magic':42},strategy_id='策略',token=token,time=1704067200)
                for key,token in (('a','token-a'),('b','token-b'),('c','missing'))})
            adapter=MT5Adapter(module,store,enabled=True)
            self.assertFalse(adapter.reconcile())
            self.assertEqual({key:row['status'] for key,row in adapter.commands.items()},
                             {'a':'accepted','b':'accepted','c':'unknown'})
            self.assertEqual([row['order'] for row in store.get('execution_journal').values()],
                             [11,14])

    def test_adapter_reconcile_stops_on_incomplete_broker_snapshot(self):
        module=SimpleNamespace(positions_get=lambda:(),orders_get=lambda:(),
            history_deals_get=lambda a,b:(),history_orders_get=lambda a,b:None)
        with tempfile.TemporaryDirectory() as directory:
            store=ExecutionStateStore(Path(directory)/'状态.json')
            store.set('pending_commands',{'x':dict(status='unknown',request={'magic':42},
                strategy_id='策略',token='token',time=1704067200)})
            adapter=MT5Adapter(module,store,enabled=True)
            self.assertFalse(adapter.reconcile())
            self.assertEqual(adapter.commands['x']['status'],'unknown')

    def test_adapter_prewrite_crash_does_not_resend(self):
        sent=[]
        module=SimpleNamespace(order_check=lambda req:SimpleNamespace(retcode=0),order_send=lambda req:sent.append(req))
        with tempfile.TemporaryDirectory() as directory:
            store=ExecutionStateStore(Path(directory)/'状态.json')
            store.set('pending_commands',{'x':dict(status='unknown',request={},strategy_id='策略',token='a',time=0)})
            adapter=MT5Adapter(module,store,enabled=True)
            adapter.service.set_live_permission('策略',True)
            self.assertEqual(adapter.submit('x',dict(action=1),'策略').retcode,-1)
            self.assertEqual(sent,[])

    def test_exclusive_state_prevents_two_live_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'状态.json'
            first=ExecutionStateStore(path,exclusive=True)
            try:
                with self.assertRaises(RuntimeError): ExecutionStateStore(path,exclusive=True)
            finally: first.close()

    def test_live_cycle_uses_closed_bars_and_does_not_repeat(self):
        import time
        import numpy as np
        from inv.实盘适配 import LiveRunner
        from inv.domain.models import Signal,SignalType
        from inv.domain.settings import StrategySettings
        now=int(time.time())
        sent=[]
        info=SimpleNamespace(trade_tick_size=.01,volume_min=.01,volume_max=10000,volume_step=.01,
            trade_contract_size=1,point=.01,digits=2,trade_tick_value=.01,trade_stops_level=0,trade_freeze_level=0,filling_mode=1)
        dtype=[('time','i8'),('open','f8'),('high','f8'),('low','f8'),('close','f8'),('spread','i4'),('tick_volume','i4')]
        rates=np.array([(now-(200-i)*86400,100,101,99,100,1,10) for i in range(200)],dtype=dtype)
        def get_rates(symbol,tf,start,count):
            self.assertEqual(start,1)
            return rates
        def send(request):
            sent.append(request)
            return SimpleNamespace(retcode=10009,order=len(sent),comment='完成')
        module=SimpleNamespace(account_info=lambda:SimpleNamespace(equity=5000,margin=0,currency='USD',margin_mode=2),
            symbol_info=lambda symbol:info,symbol_info_tick=lambda symbol:SimpleNamespace(bid=100,ask=100.01,time=now),
            positions_get=lambda:(),orders_get=lambda:(),order_check=lambda request:SimpleNamespace(retcode=0),
            order_send=send,copy_rates_from_pos=get_rates,TIMEFRAME_D1=1440,
            order_calc_margin=lambda side,symbol,volume,price:volume*price/10)
        strategy=SimpleNamespace(family='trend',state=SimpleNamespace(position=0),_calc_atr=lambda *args:None,
            compute_signals=lambda bars,i,settings:[Signal(None,'TEST',SignalType.BUY,stop_loss=95,take_profit=110,confidence=1)])
        with tempfile.TemporaryDirectory() as directory:
            adapter=MT5Adapter(module,ExecutionStateStore(Path(directory)/'状态.json'),enabled=True)
            runner=LiveRunner(module,adapter,strategy,StrategySettings('TEST',42))
            runner.cycle()
            runner.cycle()
            self.assertEqual(len(sent),1)
            self.assertLessEqual(sent[0]['volume']*5,50)
            self.assertEqual(sent[0]['price'],100.01)

    def test_default_paper_does_not_import_mt5(self):
        import sys
        import io
        from unittest.mock import patch
        import 交易运行
        history={('BTC','D1'):(self.historical_bars(),{})}
        with patch.dict(sys.modules,{'MetaTrader5':None}), patch('交易运行.save'), \
                patch('交易运行.aligned_history',return_value=history) as loader, \
                patch('sys.stdout',new=io.StringIO()):
            self.assertEqual(交易运行.main(['--mode','paper','--family','turtle']),0)
            loader.assert_called_once_with(交易运行.default_history_dir())

    def test_checkpoint_rejects_changed_strategy(self):
        import io
        from unittest.mock import patch
        import 交易运行
        history={('BTC','D1'):(self.historical_bars(),{})}
        with tempfile.TemporaryDirectory() as directory, patch('交易运行.save'), \
                patch('交易运行.aligned_history',return_value=history), \
                patch('sys.stdout',new=io.StringIO()):
            path=str(Path(directory)/'纸面.json')
            self.assertEqual(交易运行.main(['--family','turtle','--checkpoint',path]),0)
            self.assertEqual(交易运行.main(['--family','turtle','--checkpoint',path]),0)
            with self.assertRaisesRegex(ValueError,'配置不匹配'):
                交易运行.main(['--family','breakout','--checkpoint',path])


if __name__=='__main__': unittest.main()
