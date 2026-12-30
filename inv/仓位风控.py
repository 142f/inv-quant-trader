"""三种运行模式共用的仓位预算和权益风控，不依赖券商。"""
from dataclasses import dataclass
from math import isfinite
from inv.domain.models import Signal, SymbolSpec


@dataclass(frozen=True)
class RiskPolicy:
    max_leverage: float = 10.0
    max_margin_usage: float = .5
    max_drawdown: float = .25
    max_daily_loss: float = .05
    risk_per_trade: float = .01
    max_asset_exposure: float = 2.0
    max_portfolio_exposure: float = 3.0
    maintenance_margin: float = .5
    # 保证金维持率下限（百分比）；0 表示关闭该保护。
    min_margin_level: float = 200.0
    # 保证金占用缓冲：实际可用比例为 max_margin_usage * (1 - buffer)。
    margin_buffer_ratio: float = .2
    # 连续亏损次数达到该值后进入冷却；0 表示关闭。
    max_consecutive_losses: int = 0
    # 冷却 K 线数量；0 表示只在当根 K 线阻止新开仓。
    cooldown_bars: int = 0
    # 周五收盘前禁止新开仓；默认关闭，避免改变离线固定时间测试。
    weekend_flat: bool = False
    # 周五停止开仓的 UTC 小时（含该小时之后）。
    weekend_cutoff_hour: int = 20
    # 点差上限（按品种 point 计）；0 表示关闭。
    max_spread_points: float = 0.0

    def __post_init__(self):
        if not 0 < self.max_leverage <= 10:
            raise ValueError("杠杆上限必须在 (0,10] 内")
        for name in ('max_margin_usage', 'max_drawdown', 'max_daily_loss', 'risk_per_trade', 'maintenance_margin'):
            if not 0 < getattr(self, name) <= 1:
                raise ValueError(f"{name} 必须在 (0,1] 内")
        if not 0 < self.max_asset_exposure <= self.max_portfolio_exposure <= 10:
            raise ValueError("资产与组合敞口预算无效")
        if not isfinite(self.min_margin_level) or self.min_margin_level < 0:
            raise ValueError("min_margin_level 必须为非负有限数值")
        if not isfinite(self.margin_buffer_ratio) or not 0 <= self.margin_buffer_ratio < 1:
            raise ValueError("margin_buffer_ratio 必须在 [0,1) 内")
        if int(self.max_consecutive_losses) < 0:
            raise ValueError("max_consecutive_losses 必须为非负整数")
        if int(self.cooldown_bars) < 0:
            raise ValueError("cooldown_bars 必须为非负整数")
        if not 0 <= int(self.weekend_cutoff_hour) <= 23:
            raise ValueError("weekend_cutoff_hour 必须在 [0,23] 内")
        if not isfinite(self.max_spread_points) or self.max_spread_points < 0:
            raise ValueError("max_spread_points 必须为非负有限数值")


class PositionSizer:
    def __init__(self, policy: RiskPolicy):
        self.policy = policy

    def size(self, signal: Signal, price: float, equity: float, spec: SymbolSpec,
             gross_notional: float = 0, peak: float | None = None,
             portfolio_notional: float | None = None, risk_fraction: float | None = None,
             portfolio_equity: float | None = None) -> float:
        stop = signal.stop_loss
        if risk_fraction is not None and (not isfinite(risk_fraction) or risk_fraction <= 0):
            return 0.0
        if not isfinite(signal.volume) or signal.volume < 0:
            return 0.0
        if not all(isfinite(x) for x in (price, equity, gross_notional, signal.confidence)) or price <= 0 or equity <= 0:
            return 0.0
        if stop is None or not isfinite(stop) or abs(price-stop) < spec.price_tick:
            return 0.0
        confidence = min(1.0, max(0.0, signal.confidence))
        drawdown = max(0.0, 1-equity/max(peak or equity, equity))
        reduction = max(0.0, 1-drawdown/self.policy.max_drawdown)
        budget = equity * min(self.policy.risk_per_trade, risk_fraction or self.policy.risk_per_trade)
        # 网格总风险由所有层共享，禁止每层重复使用完整预算。
        budget *= confidence * reduction / max(1, int(signal.metadata.get('grid_levels', 1)))
        multiplier = spec.tick_value/spec.tick_size if spec.tick_value > 0 else spec.contract_size
        volume = budget / (abs(price-stop)*multiplier)
        requested_leverage = min(self.policy.max_leverage, .5 + 3.5*confidence*reduction)
        asset_room = equity*min(requested_leverage, self.policy.max_asset_exposure)-gross_notional
        # 组合口径统一使用全账户权益与全账户 gross；多策略分配桶只影响单策略资产预算。
        account_equity = equity if portfolio_equity is None else portfolio_equity
        portfolio_room = account_equity*min(self.policy.max_portfolio_exposure,
                                    self.policy.max_leverage*self.policy.max_margin_usage)
        portfolio_room -= portfolio_notional if portfolio_notional is not None else gross_notional
        volume = min(volume, max(0, min(asset_room, portfolio_room))/(price*spec.contract_size))
        if signal.volume > 0:
            volume = min(volume, signal.volume)
        return spec.normalize_volume(volume)


@dataclass
class RiskState:
    peak: float
    day_equity: float
    day: int | None = None
    halted: bool = False
    reason: str = ''
    previous_equity: float | None = None
    daily_halted: bool = False
    consecutive_losses: int = 0
    cooldown_until_bar: float = 0.0
    cooldown_until_ts: float = 0.0

    def record_trade_result(self, net_pnl: float, timestamp: float, policy: RiskPolicy, *,
                            bar_index: float | None = None,
                            bar_interval_seconds: float | None = None) -> bool:
        """记录一笔已平仓结果；达到连亏阈值时进入冷却。

        传入已闭合 K 线时间和周期秒数时，冷却按 K 线根数计算；否则退化为时间戳冷却。
        返回是否新触发冷却。
        """
        try:
            pnl = float(net_pnl)
        except (TypeError, ValueError):
            pnl = 0.0
        if not isfinite(pnl):
            pnl = 0.0
        if pnl < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        triggered = False
        if policy.max_consecutive_losses > 0 and self.consecutive_losses >= policy.max_consecutive_losses:
            triggered = True
            if bar_index is not None and bar_interval_seconds and bar_interval_seconds > 0:
                self.cooldown_until_bar = float(bar_index) + policy.cooldown_bars * float(bar_interval_seconds)
                self.cooldown_until_ts = 0.0
            else:
                # 无法确认周期时按自然日兜底；实盘 Runner 会传入准确周期秒数。
                self.cooldown_until_ts = float(timestamp) + policy.cooldown_bars * 86400.0
                self.cooldown_until_bar = 0.0
            self.reason = f'连续亏损 {self.consecutive_losses} 次，进入冷却'
        return triggered

    def cooldown_remaining(self, *, bar_time: float | None = None,
                            now: float | None = None) -> float:
        """返回剩余冷却秒数/K线时间跨度；未冷却返回 0。"""
        if bar_time is not None and self.cooldown_until_bar > 0:
            return max(0.0, self.cooldown_until_bar - float(bar_time))
        if now is not None and self.cooldown_until_ts > 0:
            return max(0.0, self.cooldown_until_ts - float(now))
        return 0.0

    def is_cooldown_active(self, *, bar_time: float | None = None,
                          now: float | None = None) -> bool:
        return self.cooldown_remaining(bar_time=bar_time, now=now) > 0

    def assess(self, equity: float, timestamp: float, policy: RiskPolicy) -> bool:
        if not isfinite(equity) or equity <= 0:
            self.halted, self.reason = True, '权益无效'
        day = int(timestamp//86400)
        if self.day != day:
            self.day = day
            self.day_equity = self.previous_equity if self.previous_equity is not None else self.day_equity
            self.daily_halted = False
            if not self.halted: self.reason = ''
        self.previous_equity = equity
        self.peak = max(self.peak, equity)
        if equity <= self.peak*(1-policy.max_drawdown):
            self.halted, self.reason = True, '最大回撤触发'
        if equity <= self.day_equity*(1-policy.max_daily_loss):
            self.reason = '当日亏损触发'
            self.daily_halted = True
        return not (self.halted or self.daily_halted)
