"""九类行情识别及统一策略选择；所有特征仅依赖当前及过去收盘。

v0.1 冻结：保留给既有研究与兼容入口，不属于 v0.1 策略主干。

W2 增强（默认关闭，不改变旧回测数值）：
- causal_features 新增 RSI/EMA/MACD/量能确认/唐奇安带宽/已实现波动率与外部因子合并；
- AdaptiveStrategy 增加 regime 连续确认、冷却、高周期过滤与宏观/拥挤/指标门控。
"""
from dataclasses import replace
import bisect
import numpy as np
import pandas as pd
from inv.strategy.base import BaseStrategy
from inv.domain.models import Signal, SignalType
from inv.因子数据 import attach_factors, normalize_factor_table


FAMILIES = ('fixed_grid', 'adaptive_grid', 'trend', 'breakout', 'mean_reversion', 'trend_grid', 'regime_adaptive')


def causal_features(bars, lookback=20, factors=None, factor_columns=None):
    """向量化预计算因果指标；无中心窗口、负向位移或未来填充。

    ``factors`` 为外部因子表（路径、DataFrame 或时间戳字典，见 inv.因子数据）。
    传入时按时间戳严格向后对齐合并；因子缺失列填 0，并附加 ``factor_available`` 标记。
    """
    frame = pd.DataFrame([(b.open, b.high, b.low, b.close, b.volume) for b in bars],
                         columns=['open', 'high', 'low', 'close', 'volume'])
    h, l, c = frame.high, frame.low, frame.close
    tr = pd.concat([h-l, (h-c.shift()).abs(), (l-c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14, min_periods=14).mean()
    up, down = h.diff(), -l.diff()
    plus = up.where((up > down) & (up > 0), 0).rolling(14).mean()
    minus = down.where((down > up) & (down > 0), 0).rolling(14).mean()
    dx = 100*(plus-minus).abs()/(plus+minus).replace(0, np.nan)
    mean = c.rolling(lookback).mean()
    std = c.rolling(lookback).std()

    # --- W2 新增价格衍生因子（均为因果滚动/指数均值，无未来窗口） ---
    # RSI14（Wilder 平滑）
    delta = c.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    rsi = 100.0 - 100.0/(1.0 + avg_gain/avg_loss.replace(0, np.nan))
    # 零亏损且有上涨时 RSI=100；涨跌均为 0 时记 50（中性），避免 NaN 被 fillna 成 0。
    rsi = pd.Series(np.where(
        (avg_loss <= 0) & (avg_gain > 0), 100.0,
        np.where((avg_loss <= 0) & (avg_gain <= 0), 50.0, rsi),
    ), index=c.index)
    # EMA20/50/100 与多头/空头排列：1=多头排列，-1=空头排列，0=缠绕/数据不足
    ema20 = c.ewm(span=20, adjust=False, min_periods=20).mean()
    ema50 = c.ewm(span=50, adjust=False, min_periods=50).mean()
    ema100 = c.ewm(span=100, adjust=False, min_periods=100).mean()
    ema_trend = np.where((ema20 > ema50) & (ema50 > ema100), 1,
                 np.where((ema20 < ema50) & (ema50 < ema100), -1, 0))
    # MACD 柱（DIF-DEA，国内常用口径再乘 2）
    ema12 = c.ewm(span=12, adjust=False, min_periods=12).mean()
    ema26 = c.ewm(span=26, adjust=False, min_periods=26).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False, min_periods=9).mean()
    macd_hist = (dif - dea) * 2.0
    # 量能确认：当根成交量高于 20 期均量记为 1
    vol_ma20 = frame.volume.rolling(20, min_periods=20).mean()
    volume_confirm = (frame.volume > vol_ma20).astype(float)
    # 唐奇安带宽：(上轨-下轨)/中轨（上下轨已 shift(1)，不包含当根）
    donchian_width = (h.shift(1).rolling(lookback).max()
                      - l.shift(1).rolling(lookback).min())/mean.replace(0, np.nan)
    # 已实现波动率：20 期收益率标准差（未年化）
    realized_vol = c.pct_change().rolling(20, min_periods=20).std()

    result = pd.DataFrame(dict(
        center=mean, atr=atr, adx=dx.rolling(14).mean().fillna(0),
        slope=(mean-mean.shift(5))/atr,
        z=(c-mean)/std.replace(0,np.nan),
        upper=h.shift(1).rolling(lookback).max(), lower=l.shift(1).rolling(lookback).min(),
        atr_rank=atr.rolling(100, min_periods=30).rank(pct=True),
        momentum=(c/c.shift(lookback)-1)/c.pct_change().rolling(lookback).std().replace(0,np.nan),
        width=4*std/mean, volume_z=(frame.volume-frame.volume.rolling(lookback).mean())/frame.volume.rolling(lookback).std().replace(0,np.nan),
        rsi14=rsi, ema20=ema20, ema50=ema50, ema100=ema100, ema_trend=ema_trend,
        macd_hist=macd_hist, volume_confirm=volume_confirm,
        donchian_width=donchian_width, realized_vol=realized_vol,
    ))
    if factors is not None:
        # 外部因子严格向后对齐；缺失为 NaN，末尾 fillna(0) 统一中性化，
        # 可用性由 factor_available 单独标记，避免把“缺失”误当成真实 0。
        aligned = attach_factors(bars, factors, columns=factor_columns)
        for col in aligned[0].keys():
            result[col] = [row.get(col, np.nan) for row in aligned]
    return result.fillna(0).to_dict('records')


def classify(f, price, trend_adx=25):
    """优先处理恐慌和突破，其次趋势和波动状态。"""
    if f['atr_rank'] >= .99 and abs(f['z']) >= 3:
        return 'panic'
    if f['upper'] and (price > f['upper'] or price < f['lower']):
        return 'breakout'
    if f['adx'] >= trend_adx and abs(f['slope']) >= .5:
        return 'strong_uptrend' if f['slope'] > 0 else 'strong_downtrend'
    if f['atr_rank'] >= .95:
        return 'high_volatility'
    if f['atr_rank'] <= .1:
        return 'low_volatility'
    if f['adx'] >= trend_adx*.7 and abs(f['slope']) >= .2:
        return 'weak_uptrend' if f['slope'] > 0 else 'weak_downtrend'
    return 'range'


class AdaptiveStrategy(BaseStrategy):
    def __init__(self, strategy_id, symbol, family='regime_adaptive', *, features=None,
                 params=None, factor_table=None):
        super().__init__(strategy_id, symbol)
        if family not in FAMILIES:
            raise ValueError('未知策略类型')
        self.family, self.features = family, features
        self.params = dict(params or {})
        self.fixed_center = None
        # 外部因子表（路径/DataFrame/时间戳字典均可）；默认 None 表示不启用因子门控。
        self.factor_table = normalize_factor_table(factor_table)
        self._factor_keys = sorted(self.factor_table.keys())
        # regime 连续确认与切换冷却状态（默认 confirm=1/cooldown=0 时与旧版逐根判定一致）。
        self._regime_candidate = None
        self._regime_streak = 0
        self._regime_confirmed = None
        self._regime_cooldown = 0
        # W2-P1-3：上一目标网格簿仍有效 的 grid_key，用于撤销过时挂单。
        self._active_grid_keys = set()

    def reset_state(self):
        super().reset_state()
        self.fixed_center = None
        self._regime_candidate = None
        self._regime_streak = 0
        self._regime_confirmed = None
        self._regime_cooldown = 0
        self._active_grid_keys = set()

    def regime_state(self):
        """导出 regime 迟滞/网格目标簿状态，供检查点持久化（旧检查点缺字段时按默认恢复）。"""
        return {
            'candidate': self._regime_candidate,
            'streak': self._regime_streak,
            'confirmed': self._regime_confirmed,
            'cooldown': self._regime_cooldown,
            'grid_keys': sorted(self._active_grid_keys),
        }

    def restore_regime_state(self, state):
        if not isinstance(state, dict):
            return
        self._regime_candidate = state.get('candidate')
        self._regime_streak = int(state.get('streak', 0) or 0)
        self._regime_confirmed = state.get('confirmed')
        self._regime_cooldown = int(state.get('cooldown', 0) or 0)
        grid_keys = state.get('grid_keys')
        if isinstance(grid_keys, (list, tuple, set)):
            self._active_grid_keys = set(grid_keys)

    def _confirm_regime(self, raw_regime, settings):
        """连续 N 根同 regime 才确认切换；切换后 cooldown 根内维持已确认 regime。

        confirm_bars=1 且 cooldown=0（默认）时，每根都返回当前原始 regime，
        与旧版 ``classify`` 逐根结果完全一致。
        """
        confirm_bars = max(1, int(getattr(settings, 'regime_confirm_bars', 1) or 1))
        cooldown_bars = max(0, int(getattr(settings, 'regime_cooldown_bars', 0) or 0))
        if self._regime_confirmed is None:
            self._regime_candidate = raw_regime
            self._regime_streak = 1
            self._regime_confirmed = raw_regime
            self._regime_cooldown = 0
            return raw_regime
        # 冷却期内不允许向相反行情翻转；计数仅在候选与当前原始状态一致时累积。
        if self._regime_cooldown > 0:
            self._regime_cooldown -= 1
            if raw_regime == self._regime_confirmed:
                self._regime_streak += 1
            else:
                self._regime_candidate = raw_regime
                self._regime_streak = 1
            return self._regime_confirmed
        if raw_regime == self._regime_confirmed:
            self._regime_candidate = raw_regime
            self._regime_streak = 1
            return raw_regime
        if raw_regime != self._regime_candidate:
            self._regime_candidate = raw_regime
            self._regime_streak = 1
        else:
            self._regime_streak += 1
        if self._regime_streak >= confirm_bars:
            self._regime_confirmed = raw_regime
            self._regime_cooldown = cooldown_bars
        return self._regime_confirmed

    def _aligned_factor_row(self, bars, current_index):
        """按当前 K 线时间戳取严格向后对齐的因子行；无因子表时返回空 dict。"""
        if not self.factor_table or not self._factor_keys:
            return {}
        timestamp = self._get_timestamp(bars, current_index)
        epoch = timestamp.timestamp() if hasattr(timestamp, 'timestamp') else float(timestamp)
        idx = bisect.bisect_right(self._factor_keys, epoch) - 1
        if idx < 0:
            return {'factor_available': 0}
        row = self.factor_table[self._factor_keys[idx]]
        result = {'factor_available': 1}
        for col, value in row.items():
            if isinstance(value, float) and np.isnan(value):
                result[col] = 0.0
            else:
                result[col] = value
        return result

    def _merge_factors(self, f, bars, current_index):
        """预计算特征未含因子列时，按当前 K 线补合并（不覆盖已有列）。"""
        if not self.factor_table:
            return f
        aligned = self._aligned_factor_row(bars, current_index)
        for key, value in aligned.items():
            if key not in f or f.get(key) is None:
                f[key] = value
        return f

    def _flag(self, name, settings, default=False):
        """因子开关：params 优先，其次 settings 属性，默认关闭。"""
        if name in self.params:
            return bool(self.params[name])
        return bool(getattr(settings, name, default))

    def _threshold(self, name, settings, default):
        if name in self.params and self.params[name] is not None:
            return float(self.params[name])
        value = getattr(settings, name, None)
        return float(value) if value is not None else float(default)

    def _htf_allows(self, direction, f, settings):
        """高周期趋势过滤：开启后只允许顺高周期方向的新开仓。

        ``htf_trend`` 为 1/-1/0；缺失或为 0（无明确高周期趋势）时，
        过滤开启期间不允许任何方向的新入场（平仓不受影响）。
        """
        if not getattr(settings, 'higher_timeframe_filter', False):
            return True
        try:
            htf = float(f.get('htf_trend', 0.0) or 0.0)
        except (TypeError, ValueError):
            htf = 0.0
        if direction == 1:
            return htf > 0
        if direction == -1:
            return htf < 0
        return True

    def _factor_allows(self, direction, f, settings):
        """外部因子与指标门控；所有开关默认关闭，关闭时直接放行。"""
        if direction == 0:
            return True
        # 宏观门控：XAU 顺势多单要求美元走弱或实际利率下行。
        if self._flag('require_macro_trend', settings):
            if direction == 1:
                dxy = float(f.get('dxy_return', 0.0) or 0.0)
                real_yield = float(f.get('real_yield_change', 0.0) or 0.0)
                if not (dxy < 0 or real_yield < 0):
                    return False
        # 资金费率拥挤：BTC 资金费率处于极端正值时过滤追多。
        if self._flag('funding_crowding', settings) and direction == 1:
            funding = float(f.get('funding_rate', 0.0) or 0.0)
            extreme = self._threshold('funding_extreme', settings, 0.0005)
            if funding >= extreme:
                return False
        # MACD 柱方向过滤。
        if self._flag('use_macd_filter', settings):
            hist = float(f.get('macd_hist', 0.0) or 0.0)
            if direction == 1 and hist <= 0:
                return False
            if direction == -1 and hist >= 0:
                return False
        # 量能确认：新入场需要放量（volume > 20 期均量）。
        if self._flag('use_volume_confirm', settings):
            if not float(f.get('volume_confirm', 0.0) or 0.0):
                return False
        # RSI 超买/超卖过滤：超买不追多、超卖不追空。
        if self._flag('use_rsi_filter', settings):
            rsi = float(f.get('rsi14', 50.0) or 50.0)
            overbought = self._threshold('rsi_overbought', settings, 70.0)
            oversold = self._threshold('rsi_oversold', settings, 30.0)
            if direction == 1 and rsi >= overbought:
                return False
            if direction == -1 and rsi <= oversold:
                return False
        return True

    def _entry_allowed(self, direction, f, settings):
        """新开仓统一闸门：高周期方向 + 外部因子/指标门控。"""
        return self._htf_allows(direction, f, settings) and self._factor_allows(direction, f, settings)

    def _grid_lifecycle_adjust(self, f, settings, levels, spacing):
        """W2-P1-3 网格生命周期调整（仅在 params.grid_lifecycle 开启时调用）。

        返回调整后的层数/间距、库存压力、拥挤侧、应跳过的深层 grid_key 与诊断。
        默认参数（开关关闭）不会进入本方法，旧网格数值保持不变。
        """
        from archive.inv.strategy.grid_planner import (
            dynamic_grid_spacing, trend_layer_cap,
            inventory_pressure, crowded_side,
        )
        p = self.params
        atr = float(f.get('atr', 0.0) or 0.0)
        rank = float(f.get('atr_rank', 0.0) or 0.0)
        adx = float(f.get('adx', 0.0) or 0.0)
        slope = float(f.get('slope', 0.0) or 0.0)
        position = float(self.state.position or 0.0)
        long_volume = max(position, 0.0)
        short_volume = max(-position, 0.0)
        unit_volume = float(getattr(settings, 'lot', 0.01) or 0.01)

        pressure = inventory_pressure(
            long_volume, short_volume, max(1, levels * 2), unit_volume
        )
        crowded = crowded_side(long_volume, short_volume)
        dynamic_used = False
        trend_capped = False

        if p.get('grid_dynamic_spacing', False):
            new_spacing = dynamic_grid_spacing(
                spacing, atr, rank, enabled=True,
                widen=float(p.get('grid_spacing_widen', 0.5)),
                realized_vol=f.get('realized_vol'),
                vol_baseline=p.get('grid_vol_baseline'),
            )
            dynamic_used = abs(new_spacing - spacing) > 1e-12
            spacing = new_spacing

        if p.get('grid_trend_cap', False):
            levels, trend_capped = trend_layer_cap(
                levels, adx, slope, enabled=True,
                adx_threshold=float(p.get('trend_adx', 25)),
                slope_threshold=float(p.get('grid_trend_slope', 0.5)),
                trend_max_levels=int(p.get('grid_trend_max_levels', 1)),
            )

        # 库存压力超阈值：收紧拥挤侧更深的加仓层（保留最靠近现价的若干层）。
        blocked_keys = set()
        threshold = float(p.get('grid_inventory_max_ratio', 0.0) or 0.0)
        if threshold > 0 and pressure > threshold and crowded is not None:
            keep = max(1, int(p.get('grid_inventory_max_crowded_layers', 1)))
            crowded_direction = 1 if crowded == 'long' else -1
            for level in range(keep + 1, levels + 1):
                blocked_keys.add(f"{crowded_direction}:{level}")

        return {
            'levels': levels,
            'spacing': spacing,
            'pressure': pressure,
            'crowded_side': crowded,
            'blocked_keys': blocked_keys,
            'dynamic_spacing': dynamic_used,
            'trend_capped': trend_capped,
        }

    def compute_signals(self, bars, current_index, settings):
        if current_index < max(100, settings.lookback_period+5):
            return self._hold_signal(bars, current_index, self.family)
        # 离线预计算与逐根计算使用同一个因果函数。
        if self.features is not None:
            f = dict(self.features[current_index])
            self._merge_factors(f, bars, current_index)
        else:
            f = causal_features(
                bars[max(0,current_index-199):current_index+1],
                settings.lookback_period, factors=self.factor_table,
            )[-1]
        bar = bars[current_index]
        price, atr = bar.close, f['atr']
        if atr <= 0:
            return self._hold_signal(bars, current_index, self.family)
        raw_regime = classify(f, price, self.params.get('trend_adx', 25))
        # regime 连续确认 + 切换冷却；默认参数下与逐根原始分类一致。
        regime = self._confirm_regime(raw_regime, settings)
        family = self.family
        grid_on = regime in ('range', 'low_volatility') and f['adx'] < self.params.get('trend_adx',25) and abs(f['slope']) < .5 and .1 <= f['atr_rank'] < .95
        if family == 'regime_adaptive':
            family = 'adaptive_grid' if grid_on else ('breakout' if regime == 'breakout' else 'trend')
        elif family == 'trend_grid':
            family = 'adaptive_grid' if grid_on else 'trend'
        timestamp = self._get_timestamp(bars, current_index)
        confidence = min(1, max(0, .4*min(f['adx']/40,1)+.3*min(abs(f['slope'])/2,1)+.3*min(abs(f['momentum'])/8,1)))
        metadata = dict(strategy=family, regime=regime, atr=atr, grid_on=grid_on)
        # 仅在启用 regime 迟滞时额外保留原始分类，默认路径 metadata 与旧版完全一致。
        if int(getattr(settings, 'regime_confirm_bars', 1) or 1) != 1 or \
                int(getattr(settings, 'regime_cooldown_bars', 0) or 0) != 0:
            metadata['raw_regime'] = raw_regime
        if regime == 'panic' or (family != 'fixed_grid' and regime == 'high_volatility'):
            return [Signal(timestamp,self.symbol,SignalType.CLOSE_LONG,metadata=metadata),
                    Signal(timestamp,self.symbol,SignalType.CLOSE_SHORT,metadata=metadata)]
        if family in ('fixed_grid','adaptive_grid'):
            if family == 'adaptive_grid' and not grid_on:
                return [Signal(timestamp,self.symbol,SignalType.CLOSE_LONG,metadata=metadata),
                        Signal(timestamp,self.symbol,SignalType.CLOSE_SHORT,metadata=metadata)]
            if self.fixed_center is None:
                self.fixed_center = (f['center'], atr)
            center, scale = self.fixed_center if family == 'fixed_grid' else (f['center'], atr)
            levels = self.params.get('levels', 3)
            if family == 'adaptive_grid' and f['atr_rank'] > .75:
                levels = max(1, levels//2)
            spacing = scale*self.params.get('spacing',1.0)
            # W2-P1-3 网格生命周期（默认关闭）：动态间距/强趋势限层/库存收紧。
            lifecycle = None
            if self.params.get('grid_lifecycle', False):
                lifecycle = self._grid_lifecycle_adjust(f, settings, levels, spacing)
                levels = lifecycle['levels']
                spacing = lifecycle['spacing']
            signals = []
            emitted_keys = set()
            for level in range(1, levels+1):
                for direction in (1,-1):
                    grid_key = f'{direction}:{level}'
                    limit = center-direction*spacing*level
                    if limit <= 0 or (direction == 1 and limit >= price) or (direction == -1 and limit <= price):
                        continue
                    # W2 因子/高周期门控；默认全部关闭时恒为放行，不改变网格挂单。
                    if not self._entry_allowed(direction, f, settings):
                        continue
                    # 库存压力下被收紧的深层加仓层不再输出。
                    if lifecycle is not None and grid_key in lifecycle['blocked_keys']:
                        continue
                    emitted_keys.add(grid_key)
                    signals.append(Signal(timestamp,self.symbol,SignalType.BUY if direction==1 else SignalType.SELL,
                        price=limit, stop_loss=limit-direction*atr*settings.stop_loss_atr,
                        take_profit=limit+direction*spacing, confidence=max(.3, 1-abs(f['slope'])),
                        metadata={**metadata,'order_type':'limit','grid_key':grid_key,
                                  'grid_levels':levels*2,'grid_center':center,'grid_spacing':spacing}))
            if lifecycle is not None:
                # 目标簿对账：上一目标簿中本次不再输出的键即为应撤销旧挂单。
                cancel_keys = sorted(self._active_grid_keys - emitted_keys)
                self._active_grid_keys = emitted_keys
                lifecycle_info = {
                    'inventory_pressure': lifecycle['pressure'],
                    'crowded_side': lifecycle['crowded_side'],
                    'dynamic_spacing': lifecycle['dynamic_spacing'],
                    'trend_capped': lifecycle['trend_capped'],
                    'cancel_grid_keys': cancel_keys,
                }
                for sig in signals:
                    sig.metadata['cancel_grid_keys'] = cancel_keys
                    sig.metadata['grid_lifecycle'] = lifecycle_info
            return signals
        direction = 0
        if family == 'trend':
            if f['adx'] >= self.params.get('trend_adx',25)*.7 and abs(f['momentum']) >= settings.entry_threshold:
                direction = 1 if f['slope']>0 and f['momentum']>0 else (-1 if f['slope']<0 and f['momentum']<0 else 0)
        elif family == 'breakout':
            direction = 1 if price > f['upper'] else (-1 if price < f['lower'] else 0)
        elif family == 'mean_reversion':
            # 均值回归组保持纯粹，不偷偷切换为趋势策略。
            direction = -1 if settings.entry_threshold <= f['z'] < 3 else (1 if -3 < f['z'] <= -settings.entry_threshold else 0)
            confidence = min(1, abs(f['z'])/3)
        # W2 新开仓门控（高周期方向、宏观/拥挤/指标因子）；默认关闭时不拦截。
        if direction and not self._entry_allowed(direction, f, settings):
            direction = 0
        if direction and self.state.position*direction <= 0:
            return [Signal(timestamp,self.symbol,SignalType.BUY if direction==1 else SignalType.SELL,
                price=price, stop_loss=price-direction*atr*settings.stop_loss_atr,
                take_profit=f['center'] if family=='mean_reversion' else price+direction*atr*settings.take_profit_atr,
                confidence=confidence, metadata=metadata)]
        if self.state.position and ((family=='mean_reversion' and self.state.position*(price-f['center'])>=0) or
                                    (family!='mean_reversion' and self.state.position*f['slope']<0)):
            return [Signal(timestamp,self.symbol,SignalType.CLOSE_LONG if self.state.position>0 else SignalType.CLOSE_SHORT,metadata=metadata)]
        return self._hold_signal(bars,current_index,self.family)
