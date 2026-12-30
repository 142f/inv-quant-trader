"""逐根行情驱动的共享纸面账本；回测只是离线驱动同一会话。"""
from dataclasses import asdict, replace
from math import isfinite
from statistics import median
from inv.domain.models import Bar, SignalType, SymbolSpec, BacktestResult, Trade
from inv.backtest.metrics import calculate_metrics
from inv.仓位风控 import RiskPolicy, RiskState, PositionSizer


class TradingSession:
    def __init__(self, engine, strategy, settings, spec=None, *, policy=None, warmup=0):
        from inv.backtest.engine import _ExecutionState
        self.engine, self.strategy, self.settings = engine, strategy, settings
        self.spec = spec or SymbolSpec(settings.symbol, .01, .01, 10000, .01,
                                      contract_size=100, tick_size=.01, tick_value=1)
        self.multiplier = self.spec.tick_value/self.spec.tick_size if self.spec.tick_value > 0 else self.spec.contract_size
        self.policy = policy or engine.risk_policy
        self.sizer = PositionSizer(self.policy)
        self.risk = RiskState(engine.initial_equity, engine.initial_equity)
        self.state = _ExecutionState(engine.initial_equity)
        self.state.fee_contract_size = self.spec.contract_size
        self.positions = []
        self.pending = []
        self.bars = []
        self.trades, self.attribution, self.events = [], [], []
        self.equity, self.times = [engine.initial_equity], []
        self.warmup = warmup
        self.funding = self.spread_cost = 0.0
        self.max_leverage = self.max_margin = 0.0
        self.liquidations = self.exposed_bars = 0
        self.last_time = None
        # W2-P1-2：下一根开盘执行的出场动作队列（时间止损/分批止盈），检查点持久化。
        self.exit_queue = []
        self.strategy.reset_state()

    def value(self, price):
        return self.state.cash + sum(p.direction*p.volume*price*self.multiplier for p in self.positions)

    def gross(self, price):
        return sum(p.volume*price*self.spec.contract_size for p in self.positions)

    def close(self, pos, price, timestamp, reason):
        self.state.position = pos
        before = len(self.trades)
        self.engine._close_position(self.state, price, timestamp, self.trades, self.multiplier)
        self.positions.remove(pos)
        self.state.position = None
        for trade in self.trades[before:]:
            self.strategy.update_state(trade)
            self.attribution.append(dict(strategy=getattr(pos, 'strategy_name', self.strategy.strategy_id),
                                         reason=reason, net_pnl=trade.net_pnl, side=trade.side))

    def _protect(self, bar, timestamp, gap_only=False):
        # 同根触及止损止盈取止损；已有头寸跳空先于新开仓处理。
        check = Bar(bar.timestamp, bar.open, bar.open, bar.open, bar.open) if gap_only else bar
        for pos in list(self.positions):
            self.state.position = pos
            start = len(self.trades)
            target = pos.take_profit
            if not gap_only and pos.entry_time == timestamp and getattr(pos, 'is_limit', False):
                # 新限价单无法证明先成交后触及止盈，保守推迟止盈到下一根。
                pos.take_profit = None
            self.engine._check_protection(self.state, check, timestamp, self.trades, self.multiplier)
            pos.take_profit = target
            if self.state.position is None:
                self.positions.remove(pos)
                for trade in self.trades[start:]:
                    self.strategy.update_state(trade)
                    self.attribution.append(dict(strategy=getattr(pos, 'strategy_name', self.strategy.strategy_id),
                                                 reason='保护退出', net_pnl=trade.net_pnl, side=trade.side))
        self.state.position = None

    # --- W2-P1-2 出场机制：时间止损 / 分批止盈 / 保本移动止损 ---

    def _position_key(self, pos):
        """生成持仓匹配键：优先 grid_key，否则用方向+入场时间。"""
        grid_key = getattr(pos, 'grid_key', None)
        if grid_key is not None:
            return f"grid:{grid_key}"
        return f"{pos.side}:{pos.entry_time}"

    def _find_position(self, action):
        """按检查点动作中的 grid_key 或方向+入场时间找回持仓。"""
        grid_key = action.get('grid_key')
        side = action.get('side')
        entry_time = action.get('entry_time')
        for pos in self.positions:
            if grid_key is not None and getattr(pos, 'grid_key', None) == grid_key:
                return pos
            if side and pos.side == side and entry_time is not None and \
                    abs(float(pos.entry_time) - float(entry_time)) < 1e-6:
                return pos
        return None

    def _cost_buffer(self, pos):
        """往返交易成本估算（双边佣金 + 点差），保本止损至少覆盖该缓冲。"""
        return pos.entry_price * (
            2.0 * self.engine.commission_pct + self.engine.spread_pct
        )

    def _move_to_breakeven(self, pos):
        """把止损移到入场价±往返成本缓冲；只收紧不放松（多取较高、空取较低）。"""
        buffer = self._cost_buffer(pos)
        if pos.side == 'long':
            target = pos.entry_price + buffer
            if pos.stop_loss is None or target > pos.stop_loss:
                pos.stop_loss = target
        else:
            target = pos.entry_price - buffer
            if pos.stop_loss is None or target < pos.stop_loss:
                pos.stop_loss = target

    def _partial_close(self, pos, fraction, price, timestamp, reason):
        """按比例减仓并记录一笔成交；剩余仓位的入场成本按比例分摊。

        与引擎整仓平仓口径一致（佣金/滑点/现金/Trade），但只平 ``fraction``，
        不删除剩余持仓。返回新增的 Trade；无有效成交量时返回 None。
        """
        fraction = min(1.0, max(0.0, float(fraction)))
        if fraction <= 0:
            return None
        volume = pos.volume * fraction
        if volume <= 1e-12:
            return None
        mult = self.multiplier
        fee_size = self.state.fee_contract_size or mult
        gross_pnl = (price - pos.entry_price) * pos.direction * volume * mult
        exit_commission = volume * price * self.engine.commission_pct * fee_size
        exit_slippage = volume * price * self.engine.slippage_pct * mult
        exit_cost = exit_commission + exit_slippage
        # 入场成本随成交比例分摊，避免剩余仓位在最终平仓时重复承担已平部分成本。
        entry_cost_allocated = pos.entry_cost * fraction
        pos.entry_cost -= entry_cost_allocated
        if pos.side == 'long':
            self.state.cash += volume * price * mult - exit_cost
        else:
            self.state.cash -= volume * price * mult + exit_cost
        self.state.gross_commission += exit_commission
        self.state.gross_slippage += exit_slippage
        trade = Trade(
            entry_time=pos.entry_time, exit_time=timestamp, side=pos.side,
            volume=volume, entry_price=pos.entry_price, exit_price=price,
            gross_pnl=gross_pnl, cost=entry_cost_allocated + exit_cost,
        )
        self.trades.append(trade)
        self.strategy.update_state(trade)
        self.attribution.append(dict(
            strategy=getattr(pos, 'strategy_name', self.strategy.strategy_id),
            reason=reason, net_pnl=trade.net_pnl, side=trade.side,
        ))
        pos.volume -= volume
        if pos.volume <= 1e-9:
            if pos in self.positions:
                self.positions.remove(pos)
            if self.state.position is pos:
                self.state.position = None
        return trade

    def _queue_exit_action(self, pos, kind, **extra):
        action = {
            'kind': kind,
            'grid_key': getattr(pos, 'grid_key', None),
            'side': pos.side,
            'entry_time': pos.entry_time,
            'volume': pos.volume,
        }
        action.update(extra)
        self.exit_queue.append(action)
        return action

    def cancel_pending_grid_keys(self, keys):
        """按目标簿撤销仍在 pending 中的过期网格挂单。

        回测引擎的未成交限价单只存活到下一根开盘，因此这里主要用于
        与执行层持久化订单簿对齐；返回实际移除的信号数。
        """
        if not keys:
            return 0
        wanted = {str(k) for k in keys}
        before = len(self.pending)
        self.pending = [
            signal for signal in self.pending
            if str(signal.metadata.get('grid_key')) not in wanted
        ]
        return before - len(self.pending)

    def _process_exit_queue(self, bar, timestamp):
        """在新一根 K 线开盘执行上一根收盘后排队的出场动作（严格因果）。"""
        if not self.exit_queue:
            return
        actions = list(self.exit_queue)
        self.exit_queue = []
        for action in actions:
            pos = self._find_position(action)
            if pos is None or pos.volume <= 0:
                continue
            kind = action.get('kind')
            if kind == 'time_stop':
                self.close(pos, bar.open, timestamp, '时间止损')
            elif kind == 'tp1':
                fraction = float(
                    action.get('fraction', self.settings.partial_tp_fraction) or 0.0
                )
                self._partial_close(
                    pos, fraction, bar.open, timestamp, '分批止盈TP1'
                )
                if pos in self.positions:
                    # TP1 成交后把剩余仓位止损移到保本位（覆盖往返成本）。
                    self._move_to_breakeven(pos)
                    pos.tp1_done = True
                    pos.tp1_queued = False

    def _detect_exits(self, bar, timestamp, atr):
        """在已收盘 K 线末端更新持仓根数并检测时间止损/TP1/保本激活。

        检测只依赖当根及之前的数据；实际成交统一放到下一根开盘（见 exit_queue）。
        """
        settings = self.settings
        max_holding = max(0, int(getattr(settings, 'max_holding_bars', 0) or 0))
        min_holding = max(0, int(getattr(settings, 'time_stop_min_bars', 0) or 0))
        partial_fraction = float(getattr(settings, 'partial_tp_fraction', 0.0) or 0.0)
        partial_atr = float(getattr(settings, 'partial_tp_atr', 0.0) or 0.0)
        breakeven_atr = float(getattr(settings, 'breakeven_atr', 0.0) or 0.0)
        for pos in list(self.positions):
            held = int(getattr(pos, 'bars_held', 0) or 0) + 1
            pos.bars_held = held
            # 时间止损：达到最大持仓根数且满足最小持仓约束，下一根开盘平仓。
            if (max_holding > 0 and held >= max_holding and held >= min_holding
                    and not getattr(pos, 'time_exit_queued', False)):
                pos.time_exit_queued = True
                self._queue_exit_action(pos, 'time_stop')
            # 分批止盈 TP1：当根高低价触及目标，下一根开盘按比例成交。
            if (partial_fraction > 0 and partial_atr > 0 and atr and atr > 0
                    and not getattr(pos, 'tp1_done', False)
                    and not getattr(pos, 'tp1_queued', False)):
                tp_price = pos.entry_price + pos.direction * atr * partial_atr
                touched = (bar.high >= tp_price) if pos.side == 'long' \
                    else (bar.low <= tp_price)
                if touched:
                    pos.tp1_queued = True
                    self._queue_exit_action(
                        pos, 'tp1', fraction=partial_fraction, tp_price=tp_price,
                    )
            # 盈利后保本收紧：浮盈达到 breakeven_atr*ATR 时移动到成本保本价。
            if (breakeven_atr > 0 and atr and atr > 0
                    and not getattr(pos, 'breakeven_done', False)):
                if pos.side == 'long':
                    excursion = bar.high - pos.entry_price
                else:
                    excursion = pos.entry_price - bar.low
                if excursion >= breakeven_atr * atr:
                    self._move_to_breakeven(pos)
                    pos.breakeven_done = True

    def on_bar(self, bar):
        timestamp = self.engine._to_timestamp(bar.timestamp)
        if self.last_time is not None and timestamp <= self.last_time:
            raise ValueError('行情必须严格按时间递增')
        if not all(isfinite(v) and v > 0 for v in (bar.open, bar.high, bar.low, bar.close)) or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
            raise ValueError('行情 OHLC 无效')
        if len(self.bars) < self.warmup:
            self.bars.append(bar)
            self.last_time = timestamp
            return
        self.times.append(timestamp)
        if self.last_time is not None and self.positions:
            days = (timestamp-self.last_time)/86400
            for pos in self.positions:
                cost = pos.volume*bar.open*self.spec.contract_size*self.engine.funding_daily*days
                self.state.cash -= cost
                pos.entry_cost += cost
                self.funding += cost
        # 跳空先检查维持保证金，不能用已经失效的止损伪装成未发生强平。
        if self.positions and self.value(bar.open) <= self.gross(bar.open)/self.policy.max_leverage*self.policy.maintenance_margin:
            self.liquidations += 1
            self.risk.halted,self.risk.reason=True,'跳空强平'
            for pos in list(self.positions): self.close(pos,bar.open,timestamp,'跳空强平')
        self._protect(bar, timestamp, gap_only=True)
        # 上一根收盘排队的时间止损/分批止盈在本根开盘执行。
        self._process_exit_queue(bar, timestamp)
        permitted = self.risk.assess(self.value(bar.open), timestamp, self.policy)
        if not permitted:
            self.pending = []
            for pos in list(self.positions):
                self.close(pos, bar.open, timestamp, self.risk.reason)
        # W2-P1-3：先按策略目标簿撤销过期网格挂单，再处理本根开盘信号。
        cancel_keys = set()
        for signal in self.pending:
            cancel_keys.update(signal.metadata.get('cancel_grid_keys', ()) or ())
        if cancel_keys:
            self.cancel_pending_grid_keys(cancel_keys)
        for signal in self.pending:
            if signal.signal_type == SignalType.HOLD:
                continue
            if signal.signal_type in (SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT):
                wanted = 'long' if signal.signal_type == SignalType.CLOSE_LONG else 'short'
                for pos in list(self.positions):
                    if pos.side == wanted:
                        self.close(pos, bar.open, timestamp, '信号退出')
                continue
            side = 'long' if signal.signal_type == SignalType.BUY else 'short'
            is_limit = signal.metadata.get('order_type') == 'limit'
            price = bar.open
            if is_limit:
                if (side == 'long' and bar.low > signal.price) or (side == 'short' and bar.high < signal.price):
                    continue
                # 限价买不高于委托价，卖不低于委托价。
                price = min(price, signal.price) if side == 'long' else max(price, signal.price)
                if any(getattr(p, 'grid_key', None) == signal.metadata.get('grid_key') for p in self.positions):
                    continue
            else:
                reversed_position=False
                for pos in list(self.positions):
                    if pos.side != side:
                        self.close(pos, price, timestamp, '反向信号')
                        reversed_position=True
                # 与真实执行一致：平仓后等待下一账户快照，不在同一事件乐观翻仓。
                if reversed_position:
                    continue
                if self.positions:
                    continue
            sl = signal.stop_loss
            if sl is None:
                sl = price*(.95 if side == 'long' else 1.05)
            if (side == 'long' and sl >= price) or (side == 'short' and sl <= price):
                continue
            if signal.take_profit is not None and ((side == 'long' and signal.take_profit <= price) or (side == 'short' and signal.take_profit >= price)):
                continue
            sl=self.spec.ticks_to_price(self.spec.price_to_ticks(sl))
            tp=self.spec.ticks_to_price(self.spec.price_to_ticks(signal.take_profit)) if signal.take_profit else None
            if (side=='long' and sl>=price) or (side=='short' and sl<=price):
                continue
            if tp is not None and ((side=='long' and tp<=price) or (side=='short' and tp>=price)):
                continue
            signal = replace(signal, stop_loss=sl,take_profit=tp)
            equity = self.value(price)
            volume = self.sizer.size(signal, price, equity, self.spec, self.gross(price), self.risk.peak,
                                     risk_fraction=self.settings.risk_per_trade)
            volume = self.spec.normalize_volume(volume*self.engine.partial_fill_ratio)
            if volume <= 0 or not self.risk.assess(equity, timestamp, self.policy):
                continue
            self.state.position = None
            self.engine._execute_signal(self.state, replace(signal, volume=volume), price, timestamp, self.trades, self.multiplier)
            pos = self.state.position
            if pos:
                spread = max(bar.spread, price*self.engine.spread_pct)
                # 双边点差成本在建仓时预留，平仓不再次重复扣除。
                cost = spread*volume*self.multiplier
                self.state.cash -= cost
                pos.entry_cost += cost
                self.spread_cost += cost
                pos.strategy_name = signal.metadata.get('strategy', self.strategy.strategy_id)
                pos.grid_key = signal.metadata.get('grid_key')
                pos.is_limit = is_limit
                self.positions.append(pos)
                current_equity=self.value(price)
                leverage=self.gross(price)/max(current_equity,1e-12)
                self.max_leverage=max(self.max_leverage,leverage)
                self.max_margin=max(self.max_margin,leverage/self.policy.max_leverage)
                self.events.append(dict(time=timestamp, side=side, volume=volume, price=price,
                                        strategy=pos.strategy_name, confidence=signal.confidence))
            self.state.position = None
        self.pending = []
        # 缺少逐笔路径时先检验整根最不利价的保证金，再检验保护单。
        if self.positions:
            worst = min(self.value(bar.low), self.value(bar.high))
            margin = max(self.gross(bar.low), self.gross(bar.high))/self.policy.max_leverage
            if worst <= margin*self.policy.maintenance_margin:
                price = bar.low if self.value(bar.low) <= self.value(bar.high) else bar.high
                self.liquidations += 1
                self.risk.halted, self.risk.reason = True, '保守盘中强平'
                for pos in list(self.positions):
                    self.close(pos, price, timestamp, '强平')
        self._protect(bar, timestamp)
        equity = self.value(bar.close)
        gross = self.gross(bar.close)
        self.max_leverage = max(self.max_leverage, gross/max(equity, 1e-12))
        self.max_margin = max(self.max_margin, gross/self.policy.max_leverage/max(equity, 1e-12))
        self.exposed_bars += bool(self.positions)
        allowed = self.risk.assess(equity, timestamp, self.policy)
        if not allowed:
            for pos in list(self.positions):
                self.close(pos, bar.close, timestamp, self.risk.reason)
            equity = self.value(bar.close)
        self.equity.append(equity)
        self.bars.append(bar)
        self.last_time = timestamp
        self.strategy.state.position = sum(p.direction*p.volume for p in self.positions)
        self.strategy.state.entry_price = self.positions[0].entry_price if self.positions else 0
        # 策略只得到当前已闭合数据，无法索引未来。
        if allowed:
            self.pending = list(self.strategy.compute_signals(self.bars, len(self.bars)-1, self.settings))
        # 移动止损在收盘后更新，最早下一根生效。
        atr = self.strategy._calc_atr(self.bars, len(self.bars)-1, self.settings.atr_period)
        if atr and self.engine.trailing_atr > 0:
            for pos in self.positions:
                candidate = bar.close-pos.direction*atr*self.engine.trailing_atr
                if pos.side == 'long':
                    pos.stop_loss = max(pos.stop_loss or candidate, candidate)
                else:
                    pos.stop_loss = min(pos.stop_loss or candidate, candidate)
        # W2-P1-2：收盘后更新持仓根数并检测时间止损/TP1/保本（下一根开盘执行）。
        self._detect_exits(bar, timestamp, atr)

    def result(self, *, liquidate=True):
        if liquidate and self.bars:
            for pos in list(self.positions):
                self.close(pos, self.bars[-1].close, self.last_time, '期末平仓')
            self.equity[-1] = self.state.cash
            self.strategy.state.position = 0
        # 以 UTC 每日权益计算指标，避免把小时收益误当作日收益。
        daily = {}
        for timestamp, value in zip(self.times, self.equity[1:]):
            daily[int(timestamp//86400)] = value
        if daily:
            days = range(min(daily), max(daily)+1)
            last = self.engine.initial_equity
            curve = [last]
            for day in days:
                last = daily.get(day, last)
                curve.append(last)
        else:
            curve = self.equity
        metrics = calculate_metrics(curve, self.trades, periods_per_year=365)
        # 最大回撤同时覆盖盘中各根收盘，不被每日采样掩盖。
        from inv.backtest.metrics import _max_drawdown
        dd = _max_drawdown(self.equity)
        metrics = replace(metrics, max_drawdown=dd,
                          calmar_ratio=metrics.annualized_return/dd if dd else 0)
        return BacktestResult(tuple(self.equity), tuple(self.trades), metrics, dict(
            final_equity=self.equity[-1], initial_equity=self.engine.initial_equity,
            gross_commission=self.state.gross_commission, gross_slippage=self.state.gross_slippage,
            funding=self.funding, spread_cost=self.spread_cost,
            total_costs=self.state.gross_commission+self.state.gross_slippage+self.funding+self.spread_cost,
            liquidation_count=self.liquidations, max_leverage=self.max_leverage, max_margin_usage=self.max_margin,
            exposure=self.exposed_bars/max(1, len(self.times)), risk_halted=self.risk.halted,
            risk_reason=self.risk.reason, attribution=self.attribution, events=self.events,
            timestamps=self.times, daily_equity=daily, max_position_volume=max((t.volume for t in self.trades), default=0),
            average_holding_seconds=sum(t.exit_time-t.entry_time for t in self.trades)/max(1,len(self.trades))))

    def checkpoint(self):
        """仅保存当前会话生成的状态，调用者负责原子持久化。"""
        payload={name:getattr(self,name) for name in ('equity','times','events','attribution','warmup','funding',
            'spread_cost','max_leverage','max_margin','liquidations','exposed_bars','last_time','exit_queue')}
        payload.update(state=asdict(self.state),risk=asdict(self.risk),
            positions=[vars(pos).copy() for pos in self.positions],trades=[asdict(t) for t in self.trades],
            bars=[{**asdict(b),'timestamp':self.engine._to_timestamp(b.timestamp)} for b in self.bars],
            pending=[{**asdict(s),'timestamp':s.timestamp.isoformat(),'signal_type':s.signal_type.value} for s in self.pending],
            strategy_state=asdict(self.strategy.state),fixed_center=getattr(self.strategy,'fixed_center',None))
        # W2：regime 迟滞状态（旧检查点无此字段时恢复为默认）。
        if hasattr(self.strategy, 'regime_state'):
            payload['regime_state'] = self.strategy.regime_state()
        else:
            payload['regime_state'] = None
        return payload

    @classmethod
    def restore(cls,payload,engine,strategy,settings,spec=None):
        from datetime import datetime
        from inv.backtest.engine import Position,_ExecutionState
        from inv.domain.models import Signal,Trade
        from inv.strategy.base import StrategyState
        session=cls(engine,strategy,settings,spec)
        for name in ('equity','times','events','attribution','warmup','funding','spread_cost','max_leverage',
                     'max_margin','liquidations','exposed_bars','last_time'):
            setattr(session,name,payload[name])
        session.state=_ExecutionState(**{**payload['state'],'position':None})
        session.risk=RiskState(**payload['risk'])
        for row in payload['positions']:
            fields={key:value for key,value in row.items() if key in Position.__dataclass_fields__}
            pos=Position(**fields)
            for key,value in row.items(): setattr(pos,key,value)
            session.positions.append(pos)
        session.bars=[Bar(**row) for row in payload['bars']]
        session.trades=[Trade(**row) for row in payload['trades']]
        session.pending=[Signal(**{**row,'timestamp':datetime.fromisoformat(row['timestamp']),
                                   'signal_type':SignalType(row['signal_type'])}) for row in payload['pending']]
        strategy.state=StrategyState(**payload['strategy_state'])
        if hasattr(strategy,'fixed_center'): strategy.fixed_center=payload['fixed_center']
        # W2-P1-2：出场队列与 regime 迟滞状态；旧检查点缺字段时使用默认空值。
        session.exit_queue = list(payload.get('exit_queue', []) or [])
        regime_state = payload.get('regime_state')
        if regime_state and hasattr(strategy, 'restore_regime_state'):
            strategy.restore_regime_state(regime_state)
        return session
