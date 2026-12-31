"""MT5 适配器：真实账户快照驱动共享策略、仓位和风控。

状态键约定（同一执行状态库内）：
- account_risk：账户级风控（跨策略共享，保证整账户回撤/日亏停机语义）
- risk:<strategy_id>：策略级风控（按策略命名空间独立，基于分配后的资金桶权益）
- grid_slots:<strategy_id>：策略级网格槽位（避免多策略后写覆盖）
- last_bar:<strategy_id>:<timeframe>：各策略已处理的最新闭合 K 线
- pending_commands / execution_journal：由 MT5Adapter/ExecutionService 维护
"""
from dataclasses import asdict,replace
from datetime import datetime, timedelta, timezone
import hashlib
from itertools import chain
import math
import threading
import time
from pathlib import Path
from typing import Callable

from core.execution import ExecutionService, NativeExecutionResult, DONE_RETCODE, PARTIAL_RETCODE
from inv.domain.models import Bar, SignalType, SymbolSpec
from inv.仓位风控 import RiskPolicy, RiskState, PositionSizer
from inv.告警通道 import send_alert
from inv.执行状态库 import order_fill_fields, update_execution_journal_fill

ACCOUNT_RISK_KEY='account_risk'
LEGACY_GLOBAL_KEYS=('risk','grid_slots')
PROCESSED_DEALS_PREFIX='processed_deals:'
LAST_TRADE_SYNC_PREFIX='last_trade_sync:'
TIMEFRAME_SECONDS={'M1':60,'M5':300,'M15':900,'H1':3600,'H4':14400,'D1':86400}
# 明确的瞬时券商错误可有限重试；超时/未知订单仍保持幂等阻断，不自动重发。
RETRYABLE_REJECT_CODES={10004,10005,10006,10007,10024,10032}
PERMANENT_REJECT_CODES={
    10014,  # 无效手数
    10015,  # 无效价格
    10016,  # 无效止损
    10017,  # 无效订单类型
    10018,  # 市场关闭
    10019,  # 资金不足
    10020,  # 价格变化
    10021,  # 无报价
    10022,  # 订单过期
    10023,  # 订单状态变化
    10025,  # 无变化
}


def is_retryable_retcode(retcode) -> bool:
    try:
        code = int(retcode)
    except (TypeError, ValueError):
        return False
    return code in RETRYABLE_REJECT_CODES and code not in PERMANENT_REJECT_CODES


def strategy_risk_key(strategy_id):
    return f'risk:{strategy_id}'


def strategy_grid_slots_key(strategy_id):
    return f'grid_slots:{strategy_id}'


class ModuleBroker:
    """将既有 MT5 模块接入公共执行服务，不访问旧密钥文件。"""
    def __init__(self,module):
        self.module=module
        self.lock=threading.RLock()
        self.last_result=None

    def order_send(self,request):
        result=self.module.order_send(request)
        self.last_result=result
        return result


class MT5Adapter:
    def __init__(self,module,store,*,enabled=False,max_retries=1,retry_sleep=0.0,sleep: Callable | None = None):
        self.module,self.store=module,store
        self.max_retries=max(0,int(max_retries))
        self.retry_sleep=max(0.0,float(retry_sleep))
        self._sleep=sleep or time.sleep
        self.reconcile_error=''
        self.service=ExecutionService(ModuleBroker(module),mode='live',live_enabled=enabled,state_repository=store)
        self.commands=store.get('pending_commands') or {}

    def _reset_retryable_journal(self,key,strategy_id):
        """显式瞬时拒单后，移除被拒的幂等记录，允许有限重试。

        仅用于券商已明确返回可重试拒单的场景；超时、断连、未知状态绝不重置。
        """
        identity=self.service._native_key({'key':key},f'{strategy_id}:live')
        self.service._journal.pop(identity,None)
        self.service._completed.pop(identity,None)
        self.service._uncertain={
            row['strategy_id'] for row in self.service._journal.values()
            if row.get('status')=='unknown'
        }
        if key in self.commands:
            self.commands[key]['status']='unknown'
            self.store.set('pending_commands',self.commands)
            self.store.flush()

    def _persist_fill(self,key,request,result,raw_result=None):
        row=self.commands.get(key)
        if not isinstance(row,dict):
            return
        # ExecutionService 只保留 retcode/order/comment；成交量和均价从券商原始回执提取。
        fill_source=raw_result if raw_result is not None else result
        fill=order_fill_fields(request,fill_source)
        row.update(fill)
        if int(getattr(result,'retcode',-1) or -1)==PARTIAL_RETCODE:
            row['status']='partial'
        elif int(getattr(result,'retcode',-1) or -1) in (10008,DONE_RETCODE):
            row['status']='accepted'
        update_execution_journal_fill(self.store,getattr(result,'order',0),fill)
        self.store.set('pending_commands',self.commands)
        self.store.flush()

    def submit(self,key,request,strategy_id):
        # 短评论令牌供券商历史对账，完整身份保留在本地状态。
        token='inv'+hashlib.sha256(key.encode()).hexdigest()[:20]
        request={**request,'comment':token}
        if key in self.commands and self.commands[key]['status']=='unknown':
            # 包含“预写入后、发送前”崩溃窗口；未确定时宁可暂停也不重发。
            return NativeExecutionResult(-1,'命令状态未知，等待券商对账')
        if key not in self.commands:
            check=self.module.order_check(request)
            if check is None or int(check.retcode)!=0:
                return NativeExecutionResult(-1,'券商预检未通过')
            self.commands[key]=dict(request=request,strategy_id=strategy_id,token=token,
                                    time=time.time(),status='unknown')
            self.store.set('pending_commands',self.commands)
            self.store.flush()

        result=None
        for attempt in range(self.max_retries+1):
            result=self.service.submit_native(request,strategy_id=strategy_id,idempotency_key=key)
            code=int(getattr(result,'retcode',-1) or -1)
            if result.duplicate or not is_retryable_retcode(code) or attempt>=self.max_retries:
                break
            # 明确的瞬时拒单没有形成成交；清除本次 rejected 幂等记录后退避重试。
            self._reset_retryable_journal(key,strategy_id)
            if self.retry_sleep>0:
                self._sleep(self.retry_sleep*(2**attempt))

        code=int(getattr(result,'retcode',-1) or -1)
        raw_result=getattr(getattr(self.service,'_broker',None),'last_result',None)
        if code in (10008,DONE_RETCODE,PARTIAL_RETCODE):
            self._persist_fill(key,request,result,raw_result)
        elif code not in (-1,10012,10031,10027):
            self.commands[key]['status']='rejected'
            self.commands[key]['reject_reason']=str(getattr(result,'comment','') or '')
            self.store.set('pending_commands',self.commands)
            self.store.flush()
            send_alert('P1','订单被拒',f'策略 {strategy_id} 的订单被券商拒绝：{result.comment}',
                       context={'strategy_id':strategy_id,'retcode':code,'key':key},
                       key=f'order-rejected:{strategy_id}:{code}')
        elif code in (-1,10012,10031,10027):
            # 超时/断连/未知结果保持 unknown，等待历史对账，不自动重发。
            self.commands[key]['status']='unknown'
            self.store.set('pending_commands',self.commands)
            self.store.flush()
        return result

    def reconcile(self):
        self.reconcile_error=''
        unknown=[(key,row) for key,row in self.commands.items() if row['status']=='unknown']
        if not unknown: return True
        start=datetime.fromtimestamp(min(row['time'] for _,row in unknown)-3600,timezone.utc)
        end=datetime.now(timezone.utc)+timedelta(seconds=10)
        positions=self.module.positions_get()
        orders=self.module.orders_get()
        deals=self.module.history_deals_get(start,end)
        history=self.module.history_orders_get(start,end)
        if any(value is None for value in (positions,orders,deals,history)):
            self.reconcile_error='券商持仓、挂单或历史成交快照不完整，无法确认未知订单'
            return False
        wanted={(row['token'],row['request'].get('magic')) for _,row in unknown}
        first_matches={}
        for item in chain(positions,orders,deals,history):
            identity=(getattr(item,'comment',''),getattr(item,'magic',None))
            if identity in wanted: first_matches.setdefault(identity,item)
        for key,row in unknown:
            # 查询为空不证明未成交，未知命令持续阻止开仓。
            match=first_matches.get((row['token'],row['request'].get('magic')))
            if match is not None:
                result=NativeExecutionResult(DONE_RETCODE,'券商历史已确认',order=int(match.ticket))
                self.service.reconcile_confirmed(row['request'],row['strategy_id'],result,idempotency_key=key)
                row['status']='accepted'
                fill=order_fill_fields(row.get('request'),match)
                row.update(fill)
                update_execution_journal_fill(self.store,int(match.ticket),fill)
        self.store.set('pending_commands',self.commands)
        self.store.flush()
        return all(row['status']!='unknown' for row in self.commands.values())


class LiveRunner:
    def __init__(self,module,adapter,strategy,settings,*,timeframe='D1',policy=None,allocation=1.0,
                 min_lot_fallback=False,allow_other_magic=False,metrics=None,alert_sender=None,
                 max_spread_pct=0.0):
        self.mt5,self.adapter,self.strategy,self.settings=module,adapter,strategy,settings
        self.timeframe=timeframe
        self.metrics=metrics
        self.alert_sender=alert_sender or send_alert
        self.last_trade_sync=adapter.store.get(LAST_TRADE_SYNC_PREFIX+settings.strategy_id)
        processed=adapter.store.get(PROCESSED_DEALS_PREFIX+settings.strategy_id) or []
        self.processed_deal_tickets={int(ticket) for ticket in processed if ticket is not None}
        self.allocation=float(allocation)
        if not 0<self.allocation<=1:
            raise ValueError('资金分配比例必须在 (0,1] 内')
        # 小资金模拟盘适配：风险预算折算后不足最小手数时，允许以最小手数开仓（需通过止损亏损上限检查）。
        self.min_lot_fallback=bool(min_lot_fallback)
        # 模拟盘旁路模式：按家族派生独立 magic 后，对冲账户允许与其他策略同品种共存。
        self.allow_other_magic=bool(allow_other_magic)
        self.strategy_id=settings.strategy_id
        self.bar_key=f'last_bar:{self.strategy_id}:{timeframe}'
        self.risk_key=strategy_risk_key(self.strategy_id)
        self.grid_slots_key=strategy_grid_slots_key(self.strategy_id)
        self.policy=policy or RiskPolicy()
        try:
            max_spread_pct=float(max_spread_pct or 0.0)
        except (TypeError,ValueError) as exc:
            raise ValueError('max_spread_pct 必须为非负有限数值') from exc
        if not math.isfinite(max_spread_pct) or not 0<=max_spread_pct<=1:
            raise ValueError('max_spread_pct 必须在 [0,1] 内')
        self.max_spread_pct=max_spread_pct
        self.sizer=PositionSizer(self.policy)
        # 旧版共享全局键语义不清，存在时拒绝启动，要求人工核对持仓后再迁移。
        legacy=[key for key in LEGACY_GLOBAL_KEYS if key in adapter.store.values]
        if legacy:
            raise RuntimeError('检测到旧版全局状态键（'+','.join(legacy)+'），请核对持仓并人工迁移后再启动')
        saved=adapter.store.get(self.risk_key)
        self.risk=RiskState(**saved) if saved else None
        self.account_risk=None
        self.last_bar=adapter.store.get(self.bar_key)
        self.grid_slots=adapter.store.get(self.grid_slots_key) or {}

    def _alert(self,level,title,message,context=None,key=None):
        """告警入口；任何告警实现异常都不得影响交易主流程。"""
        try:
            self.alert_sender(level,title,message,context=context,key=key)
        except Exception:
            pass

    def _record_metric(self,event_type,**fields):
        if self.metrics is None:
            return None
        try:
            return self.metrics.record(event_type,strategy=self.strategy_id,**fields)
        except Exception:
            return None

    @staticmethod
    def margin_level(account):
        """优先使用券商 margin_level；缺失时用 equity/margin*100 计算，无保证金视为无限大。"""
        raw=getattr(account,'margin_level',None)
        try:
            if raw is not None and math.isfinite(float(raw)) and float(raw)>0:
                return float(raw)
        except (TypeError,ValueError):
            pass
        margin=float(getattr(account,'margin',0) or 0)
        equity=float(getattr(account,'equity',0) or 0)
        if margin<=0 or equity<=0:
            return math.inf
        return equity/margin*100.0

    def _effective_margin_usage(self):
        buffer_ratio=getattr(self.policy,'margin_buffer_ratio',0.0)
        try:
            buffer_ratio=min(0.999,max(0.0,float(buffer_ratio)))
        except (TypeError,ValueError):
            buffer_ratio=0.0
        return max(0.0,float(self.policy.max_margin_usage)*(1-buffer_ratio))

    def _gross_notional(self,positions,orders,tick):
        """按全账户持仓与挂单的当前名义价值计算 gross。"""
        total=0.0
        for item in chain(positions or (),orders or ()):
            item_info=self.mt5.symbol_info(item.symbol)
            item_tick=self.mt5.symbol_info_tick(item.symbol)
            if item_info is None or item_tick is None:
                raise RuntimeError('组合敞口无法核对')
            volume=getattr(item,'volume',None)
            if volume is None:
                volume=getattr(item,'volume_current',0)
            total += float(volume)*float(item_info.trade_contract_size)*float(item_tick.ask)
        return total

    def _sync_closed_trades(self,bar_time):
        """从历史成交同步已平仓盈亏，更新连亏/冷却状态；按 ticket 去重。"""
        if self.risk is None:
            return
        now=datetime.now(timezone.utc)
        start_ts=self.last_trade_sync or (time.time()-7*86400)
        start=datetime.fromtimestamp(start_ts,timezone.utc)
        try:
            deals=self.mt5.history_deals_get(start,now)
        except Exception:
            deals=None
        if deals is None:
            return
        interval=TIMEFRAME_SECONDS.get(self.timeframe,86400)
        for deal in sorted(deals,key=lambda row: float(getattr(row,'time',0) or 0)):
            if getattr(deal,'magic',None) != self.settings.magic:
                continue
            ticket=getattr(deal,'ticket',None)
            if ticket is None or int(ticket) in self.processed_deal_tickets:
                continue
            entry=getattr(deal,'entry',None)
            # DEAL_ENTRY_OUT=1，DEAL_ENTRY_INOUT=2；只统计平仓/反向成交。
            if entry not in (1,2):
                continue
            pnl=sum(float(getattr(deal,name,0) or 0) for name in ('profit','commission','swap'))
            self.risk.record_trade_result(
                pnl,float(getattr(deal,'time',time.time()) or time.time()),self.policy,
                bar_index=bar_time,bar_interval_seconds=interval,
            )
            self.processed_deal_tickets.add(int(ticket))
            self.last_trade_sync=max(self.last_trade_sync or 0.0,
                                     float(getattr(deal,'time',time.time()) or time.time()))
        self.last_trade_sync=max(self.last_trade_sync or 0.0,time.time())

    def _new_order_block_reason(self,tick,info,bar_time):
        """返回新开仓阻止原因；None 表示允许进入信号/下单检查。平仓信号不受此限制。"""
        if self.risk is not None and self.risk.is_cooldown_active(bar_time=bar_time):
            remaining=self.risk.cooldown_remaining(bar_time=bar_time)
            return f'连亏冷却中，剩余约 {remaining:.0f} 秒/K线时间'
        if getattr(self.policy,'weekend_flat',False):
            cutoff=int(getattr(self.policy,'weekend_cutoff_hour',20) or 20)
            server_time=datetime.fromtimestamp(float(tick.time),timezone.utc)
            if server_time.weekday()==4 and server_time.hour>=cutoff:
                return f'周五 {cutoff:02d}:00 UTC 后周末保护，禁止新开仓'
        max_spread=float(getattr(self.policy,'max_spread_points',0.0) or 0.0)
        max_spread_pct=float(getattr(self,'max_spread_pct',0.0) or 0.0)
        if max_spread_pct>0:
            bid=float(getattr(tick,'bid',0) or 0)
            ask=float(getattr(tick,'ask',0) or 0)
            if bid<=0 or ask<bid:
                return '报价无效，无法校验相对点差上限'
            spread_pct=(ask-bid)/((ask+bid)/2)
            if spread_pct>max_spread_pct:
                return f'点差 {spread_pct*100:.3f}% 超过阈值 {max_spread_pct*100:.3f}%'
        if max_spread>0 and info.point>0:
            raw_spread=getattr(tick,'spread',None)
            try:
                if raw_spread is not None and math.isfinite(float(raw_spread)) and float(raw_spread)>=0:
                    spread_points=float(raw_spread)
                else:
                    spread_points=(float(tick.ask)-float(tick.bid))/float(info.point)
            except (TypeError,ValueError):
                spread_points=(float(tick.ask)-float(tick.bid))/float(info.point)
            if spread_points>max_spread:
                return f'点差 {spread_points:.1f} points 超过阈值 {max_spread:.1f}'
        return None

    def cycle(self):
        mt5=self.mt5
        account=mt5.account_info()
        if account is None or not math.isfinite(account.equity) or account.equity<=0:
            raise RuntimeError('账户权益不可用，停止新增订单')
        if getattr(account,'currency','USD')!='USD': raise RuntimeError('当前公开研究配置仅支持美元账户')
        info=mt5.symbol_info(self.settings.symbol)
        tick=mt5.symbol_info_tick(self.settings.symbol)
        positions=mt5.positions_get()
        orders=mt5.orders_get()
        if info is None or tick is None or positions is None or orders is None:
            raise RuntimeError('账户或行情快照不完整')
        if time.time()-tick.time>30 or tick.bid<=0 or tick.ask<tick.bid:
            raise RuntimeError('报价无效或过期')
        spec=SymbolSpec(self.settings.symbol,info.trade_tick_size,info.volume_min,info.volume_max,info.volume_step,
                        contract_size=info.trade_contract_size,point=info.point,digits=info.digits,
                        tick_size=info.trade_tick_size,tick_value=info.trade_tick_value,
                        stops_level=info.trade_stops_level,freeze_level=info.trade_freeze_level)
        strategy_id=self.strategy_id
        bucket_equity=account.equity*self.allocation
        margin_level=self.margin_level(account)
        self._record_metric('权益',equity=account.equity,margin=account.margin,
                            margin_level=None if math.isinf(margin_level) else margin_level,
                            symbol=self.settings.symbol)
        service=self.adapter.service
        service.set_live_permission(strategy_id,True)
        service.begin_cycle(strategy_id,100)
        reconciled=self.adapter.reconcile()
        # 账户级风控：所有策略共享同一份状态，防止整账户回撤/日亏停机语义退化。
        saved_account=self.adapter.store.get(ACCOUNT_RISK_KEY)
        account_risk=RiskState(**saved_account) if saved_account else RiskState(account.equity,account.equity)
        account_allowed=account_risk.assess(account.equity,tick.time,self.policy)
        self.account_risk=account_risk
        # 策略级风控：按 strategy_id 命名空间独立持久化，以分配后的资金桶权益评估。
        saved=self.adapter.store.get(self.risk_key)
        self.risk=RiskState(**saved) if saved else RiskState(bucket_equity,bucket_equity)
        strategy_allowed=self.risk.assess(bucket_equity,tick.time,self.policy)
        own=[p for p in positions if p.symbol==self.settings.symbol and p.magic==self.settings.magic]
        own_orders=[o for o in orders if o.symbol==self.settings.symbol and o.magic==self.settings.magic]

        # 保证金维持率保护：只暂停新开仓并撤销挂单，不主动平掉已有持仓。
        min_margin_level=float(getattr(self.policy,'min_margin_level',0.0) or 0.0)
        margin_level_breach=(
            min_margin_level>0 and math.isfinite(margin_level) and margin_level<min_margin_level
        )
        if margin_level_breach:
            reason=f'保证金维持率 {margin_level:.2f}% 低于阈值 {min_margin_level:.2f}%，暂停新开仓并撤销挂单'
            self._alert('P0','保证金不足',reason,
                        context={'strategy_id':strategy_id,'margin_level':margin_level,
                                 'threshold':min_margin_level,'equity':account.equity,
                                 'margin':account.margin},
                        key=f'margin-level:{strategy_id}')
            self._record_metric('风控拦截',reject_reason=reason,equity=account.equity,
                                margin=account.margin,
                                margin_level=None if math.isinf(margin_level) else margin_level)
            self._cancel(own_orders,strategy_id,int(tick.time))
            self._persist()
            return dict(status='保证金保护',positions=len(own),reason=reason,
                        margin_level=margin_level)

        effective_margin_usage=self._effective_margin_usage()
        margin_ok=account.margin<=account.equity*effective_margin_usage
        allowed=account_allowed and strategy_allowed and margin_ok
        own_exposure=sum(p.volume*spec.contract_size*tick.ask for p in own)
        own_exposure+=sum(o.volume_current*spec.contract_size*tick.ask for o in own_orders)
        exposure_ok=own_exposure<=account.equity*self.allocation*self.policy.max_asset_exposure
        allowed=allowed and exposure_ok
        gross=self._gross_notional(positions,orders,tick)
        gross_ok=gross<=account.equity*self.policy.max_portfolio_exposure
        allowed=allowed and gross_ok
        emergency=bool(self.adapter.store.get('emergency_stop')) or Path('运行状态/紧急停止').exists()
        if not allowed or emergency:
            self._cancel(own_orders,strategy_id,int(tick.time))
            for pos in own: self._close(pos,tick,strategy_id,int(tick.time))
            self._persist()
            if emergency:
                reason='紧急停止'
                self._alert('P0','紧急停止',reason,context={'strategy_id':strategy_id},
                            key=f'emergency:{strategy_id}')
            elif not account_allowed:
                reason=account_risk.reason or '账户级风控'
                self._alert('P0','账户风险停机',reason,context={'strategy_id':strategy_id},
                            key=f'account-risk:{strategy_id}:{reason}')
            elif not strategy_allowed:
                reason=self.risk.reason or '策略级风控'
                self._alert('P0','策略风险停机',reason,context={'strategy_id':strategy_id},
                            key=f'strategy-risk:{strategy_id}:{reason}')
            elif not margin_ok:
                reason='账户保证金占用超限'
                self._alert('P0','保证金占用超限',reason,
                            context={'strategy_id':strategy_id,'margin':account.margin,
                                     'equity':account.equity,'usage_limit':effective_margin_usage},
                            key=f'margin-usage:{strategy_id}')
            elif not exposure_ok:
                reason='单策略敞口超限'
            else:
                reason='组合敞口超限'
            return dict(status='风险暂停',positions=len(own),reason=reason)
        if not reconciled:
            reason=self.adapter.reconcile_error or '存在未知订单，等待券商历史对账'
            self._alert('P1','订单对账阻断',reason,context={'strategy_id':strategy_id},
                        key=f'reconcile-blocked:{strategy_id}')
            self._persist()
            return dict(status='等待订单对账',reason=reason)
        timeframe=getattr(mt5,'TIMEFRAME_'+self.timeframe)
        rates=mt5.copy_rates_from_pos(self.settings.symbol,timeframe,1,400)
        if rates is None or len(rates)<120: raise RuntimeError('已收盘历史不足')
        bars=[Bar(float(r['time']),float(r['open']),float(r['high']),float(r['low']),float(r['close']),
                  spread=float(r['spread'])*info.point,volume=float(r['tick_volume'])) for r in rates]
        bar_time=bars[-1].timestamp
        if self.last_bar is not None and bar_time<=self.last_bar:
            return dict(status='等待下一根收盘')
        self._sync_closed_trades(bar_time)
        new_order_block_reason=self._new_order_block_reason(tick,info,bar_time)
        # 同品种只允许一个策略管理，避免多策略混合净持仓归属不清；对冲账户+家族独立 magic 的模拟盘旁路例外。
        foreign=[p for p in positions if p.symbol==self.settings.symbol and p.magic!=self.settings.magic]
        if foreign and not (self.allow_other_magic and getattr(account,'margin_mode',-1)==2):
            raise RuntimeError('同品种存在其他策略持仓，拒绝混合净持仓归属')
        if 'grid' in self.strategy.family and getattr(account,'margin_mode',-1)!=2:
            raise RuntimeError('多层双向网格需要 MT5 对冲持仓账户')
        self.strategy.state.position=sum(p.volume*(1 if p.type==0 else -1) for p in own)
        signals=self.strategy.compute_signals(bars,len(bars)-1,self.settings)
        self._cancel(own_orders,strategy_id,bar_time)
        asset_gross=sum(p.volume*spec.contract_size*tick.ask for p in own)
        reserved_margin=account.margin
        # 移动保护单使用已收盘 ATR，与纸面模式相同；只向盈利方向收紧。
        atr=self.strategy._calc_atr(bars,len(bars)-1,self.settings.atr_period)
        if atr:
            for pos in own:
                desired=bars[-1].close-(1 if pos.type==0 else -1)*atr*3
                sl=max(pos.sl,desired) if pos.type==0 else min(pos.sl or desired,desired)
                sl=spec.ticks_to_price(spec.price_to_ticks(sl))
                distance=max(info.trade_stops_level,info.trade_freeze_level)*info.point
                valid=(sl<tick.bid-distance) if pos.type==0 else (sl>tick.ask+distance)
                if valid and abs(sl-pos.sl)>=spec.price_tick:
                    self.adapter.submit(f'{strategy_id}:{bar_time}:trail:{pos.ticket}',
                        dict(action=6,position=pos.ticket,symbol=pos.symbol,magic=self.settings.magic,sl=sl,tp=pos.tp),strategy_id)
        for index,signal in enumerate(signals):
            if signal.signal_type==SignalType.HOLD: continue
            if signal.signal_type in (SignalType.CLOSE_LONG,SignalType.CLOSE_SHORT):
                target=0 if signal.signal_type==SignalType.CLOSE_LONG else 1
                for pos in own:
                    if pos.type==target: self._close(pos,tick,strategy_id,bar_time)
                continue
            buy=signal.signal_type==SignalType.BUY
            limit=signal.metadata.get('order_type')=='limit'
            if new_order_block_reason:
                self._record_metric('风控拦截',reject_reason=new_order_block_reason,
                                    expected_price=signal.price,requested_volume=signal.volume)
                continue
            if limit and any(self.grid_slots.get(getattr(p,'comment',''))==signal.metadata.get('grid_key') for p in own):
                continue
            if not limit and own:
                for pos in own:
                    if pos.type != (0 if buy else 1): self._close(pos,tick,strategy_id,bar_time)
                # 已有持仓变化留待下一快照确认，不基于乐观平仓结果立即翻仓。
                continue
            price=signal.price if limit else (tick.ask if buy else tick.bid)
            price=spec.ticks_to_price(spec.price_to_ticks(price))
            if signal.stop_loss is None: continue
            sl=spec.ticks_to_price(spec.price_to_ticks(signal.stop_loss))
            tp=spec.ticks_to_price(spec.price_to_ticks(signal.take_profit)) if signal.take_profit else 0.
            distance=max(info.trade_stops_level,info.trade_freeze_level)*info.point
            if (buy and sl>=price-distance) or (not buy and sl<=price+distance): continue
            if tp and ((buy and tp<=price+distance) or (not buy and tp>=price-distance)): continue
            if limit and ((buy and price>=tick.ask-distance) or (not buy and price<=tick.bid+distance)): continue
            # 每笔下单前重新读取全账户持仓/挂单并计算 gross，避免只在周期开头校验一次。
            fresh_positions=mt5.positions_get()
            fresh_orders=mt5.orders_get()
            if fresh_positions is None or fresh_orders is None:
                raise RuntimeError('下单前账户快照不完整')
            gross=self._gross_notional(fresh_positions,fresh_orders,tick)
            asset_gross=sum(
                p.volume*spec.contract_size*tick.ask
                for p in fresh_positions
                if p.symbol==self.settings.symbol and p.magic==self.settings.magic
            )
            volume=self.sizer.size(replace(signal,stop_loss=sl,take_profit=tp),price,bucket_equity,spec,
                                   asset_gross,self.risk.peak,gross,
                                   risk_fraction=self.settings.risk_per_trade,
                                   portfolio_equity=account.equity)
            if volume<=0:
                if not self.min_lot_fallback: continue
                # 小资金模拟盘自动适配：按最小手数开仓，但该手数打到止损的亏损不得超过单日亏损上限。
                multiplier=spec.tick_value/spec.tick_size if spec.tick_value>0 else spec.contract_size
                min_loss=abs(price-sl)*multiplier*spec.volume_min
                if min_loss>bucket_equity*self.policy.max_daily_loss: continue
                volume=spec.volume_min
            order_type=(2 if buy else 3) if limit else (0 if buy else 1)
            margin=mt5.order_calc_margin(0 if buy else 1,self.settings.symbol,volume,price)
            margin_capacity=account.equity*self._effective_margin_usage()
            if margin is None or margin+reserved_margin>margin_capacity:
                reason='单笔订单保证金超过缓冲后的可用上限'
                self._alert('P1','保证金不足',reason,
                            context={'strategy_id':strategy_id,'required_margin':margin,
                                     'reserved_margin':reserved_margin,'capacity':margin_capacity},
                            key=f'order-margin:{strategy_id}')
                self._record_metric('风控拦截',reject_reason=reason,expected_price=price,
                                    requested_volume=volume,equity=account.equity,margin=account.margin,
                                    margin_level=self.margin_level(account))
                continue
            request=dict(action=5 if limit else 1,symbol=self.settings.symbol,magic=self.settings.magic,
                         type=order_type,volume=volume,price=price,sl=sl,tp=tp,deviation=20,
                         type_time=0,type_filling=2 if limit else self._filling(info))
            key=f'{strategy_id}:{bar_time}:{index}'
            started=time.perf_counter()
            result=self.adapter.submit(key,request,strategy_id)
            latency_ms=(time.perf_counter()-started)*1000.0
            fill=order_fill_fields(request,result)
            accepted=result.retcode in (10008,10009,10010)
            fill_price=fill.get('avg_price') or price
            adverse_slippage=(fill_price-price)*(1 if buy else -1) if accepted else None
            if accepted:
                self._record_metric(
                    '成交',expected_price=price,fill_price=fill_price,slippage=adverse_slippage,
                    latency_ms=latency_ms,requested_volume=fill['requested_volume'],
                    filled_volume=fill['filled_volume'],remaining_volume=fill['remaining_volume'],
                    equity=account.equity,margin=account.margin,
                    margin_level=None if math.isinf(self.margin_level(account)) else self.margin_level(account),
                )
            else:
                self._record_metric(
                    '拒单',expected_price=price,latency_ms=latency_ms,
                    requested_volume=fill['requested_volume'],reject_reason=str(result.comment),
                    equity=account.equity,margin=account.margin,
                    margin_level=None if math.isinf(self.margin_level(account)) else self.margin_level(account),
                )
            if not accepted: break
            if limit:
                self.grid_slots['inv'+hashlib.sha256(key.encode()).hexdigest()[:20]]=signal.metadata.get('grid_key')
            filled_volume=fill['filled_volume'] or volume
            asset_gross+=filled_volume*fill_price*spec.contract_size
            gross+=filled_volume*fill_price*spec.contract_size
            if margin is not None and fill['requested_volume']>0:
                reserved_margin+=margin*(filled_volume/fill['requested_volume'])
        self.last_bar=bar_time
        self._persist()
        return dict(status='周期完成',signals=len(signals))

    @staticmethod
    def _filling(info):
        return 0 if info.filling_mode & 1 else (1 if info.filling_mode & 2 else 2)

    def _cancel(self,orders,strategy_id,bar_time):
        for order in orders:
            result=self.adapter.submit(f'{strategy_id}:{bar_time}:cancel:{order.ticket}',
                dict(action=8,order=order.ticket,symbol=order.symbol,magic=self.settings.magic),strategy_id)
            if result.retcode not in (10008,10009,10010): raise RuntimeError('撤单尚未确认，停止重新布单')

    def _close(self,pos,tick,strategy_id,bar_time):
        info=self.mt5.symbol_info(pos.symbol)
        return self.adapter.submit(f'{strategy_id}:{bar_time}:close:{pos.ticket}',
            dict(action=1,position=pos.ticket,symbol=pos.symbol,magic=self.settings.magic,
                 type=1 if pos.type==0 else 0,volume=pos.volume,price=tick.bid if pos.type==0 else tick.ask,
                 deviation=20,type_filling=self._filling(info)),strategy_id)

    def _persist(self):
        if self.risk is not None:
            self.adapter.store.set(self.risk_key,asdict(self.risk))
        if self.account_risk is not None:
            self.adapter.store.set(ACCOUNT_RISK_KEY,asdict(self.account_risk))
        self.adapter.store.set(self.bar_key,self.last_bar)
        self.adapter.store.set(self.grid_slots_key,self.grid_slots)
        self.adapter.store.set(PROCESSED_DEALS_PREFIX+self.strategy_id,sorted(self.processed_deal_tickets))
        if self.last_trade_sync is not None:
            self.adapter.store.set(LAST_TRADE_SYNC_PREFIX+self.strategy_id,self.last_trade_sync)
        self.adapter.store.flush()