"""策略 4：网格规划器

基于经典网格交易法，在价格区间内设置多层买入/卖出挂单。
适用于震荡行情，通过低买高卖积累利润。

参考：
  "Grid Trading: The Automatic Trading System" - 多种来源的经典网格策略

核心逻辑：
- 在预设的价格区间 [min_price, max_price] 内划分 N 层网格
- 每层设置买入和卖出挂单
- 价格上涨时卖出，价格下跌时买入
- 自动调整网格层数以控制风险敞口
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from inv.strategy.base import BaseStrategy
from inv.domain.models import Bar, Signal, SignalType, TargetBook
from inv.domain.settings import StrategySettings


class GridPlanner(BaseStrategy):
    """网格策略规划器。"""

    def compute_signals(
        self,
        bars: Sequence[Bar],
        current_index: int,
        settings: StrategySettings,
    ) -> Sequence[Signal]:
        if current_index < 1:
            return self._hold_signal(bars, current_index, "grid")

        current_price = float(bars[current_index].close)
        timestamp = self._get_timestamp(bars, current_index)

        min_price = settings.min_price
        max_price = settings.max_price
        grid_levels = settings.window if settings.window > 0 else 6
        tp_dist = settings.tp_dist if settings.tp_dist > 0 else 0.001
        sl_dist = settings.sl_dist if settings.sl_dist > 0 else 0.002

        # 计算网格层
        price_range = max(max_price - min_price, 0.001)
        grid_step = price_range / grid_levels

        # 计算当前价格所处的网格位置
        grid_position = int((current_price - min_price) / grid_step)
        grid_position = max(0, min(grid_position, grid_levels - 1))

        # 网格中线价格
        grid_center = min_price + (grid_position + 0.5) * grid_step

        # 信号逻辑
        has_long = self.state.position > 0
        has_short = self.state.position < 0

        # 价格低于网格中心一定比例 → 买入
        buy_threshold = grid_center * (1 - tp_dist * 2)
        # 价格高于网格中心一定比例 → 卖出
        sell_threshold = grid_center * (1 + tp_dist * 2)

        signals: list[Signal] = []

        if current_price <= buy_threshold and not has_long:
            # 计算 ATR 用于动态网格间距
            atr = self._calc_atr(bars, current_index, settings.atr_period)
            sl_price = current_price * (1 - sl_dist * 3)
            tp_price = grid_center

            confidence = max(0.3, min(1.0, (buy_threshold - current_price) / (buy_threshold * 0.01 + 1e-12)))
            signals.append(Signal(
                timestamp=timestamp, symbol=self.symbol,
                signal_type=SignalType.BUY, price=current_price,
                stop_loss=sl_price, take_profit=tp_price,
                confidence=min(1.0, confidence),
                metadata={
                    "strategy": "grid", "grid_level": grid_position,
                    "grid_center": grid_center, "grid_step": grid_step,
                    "atr": atr or 0.0,
                },
            ))

        elif current_price >= sell_threshold and not has_short:
            sl_price = current_price * (1 + sl_dist * 3)
            tp_price = grid_center

            confidence = max(0.3, min(1.0, (current_price - sell_threshold) / (sell_threshold * 0.01 + 1e-12)))
            signals.append(Signal(
                timestamp=timestamp, symbol=self.symbol,
                signal_type=SignalType.SELL, price=current_price,
                stop_loss=sl_price, take_profit=tp_price,
                confidence=min(1.0, confidence),
                metadata={
                    "strategy": "grid", "grid_level": grid_position,
                    "grid_center": grid_center, "grid_step": grid_step,
                },
            ))

        # 平仓逻辑：价格回到网格中心
        if has_long and current_price >= grid_center:
            signals.append(Signal(
                timestamp=timestamp, symbol=self.symbol,
                signal_type=SignalType.CLOSE_LONG,
                metadata={"strategy": "grid", "reason": "网格中轨平多"},
            ))
        elif has_short and current_price <= grid_center:
            signals.append(Signal(
                timestamp=timestamp, symbol=self.symbol,
                signal_type=SignalType.CLOSE_SHORT,
                metadata={"strategy": "grid", "reason": "网格中轨平空"},
            ))

        return signals if signals else self._hold_signal(bars, current_index, "grid")


# ===========================================================================
# W2-P1-3 网格生命周期：动态间距 / 强趋势限层 / 库存压力 / 目标挂单簿对账
#
# 以下纯函数默认全部关闭或返回中性结果；只有调用方显式传入启用参数时才改变数值，
# 因此旧网格回测（未传新参数）的间距、层数与挂单集合保持不变。
# ===========================================================================

@dataclass
class GridOrder:
    """目标网格挂单（决策层输出，不直接等于成交回报）。"""

    grid_key: str
    side: str  # "long"=限价买入，"short"=限价卖出
    price: float
    level: int = 0
    volume: float = 0.0
    metadata: dict = field(default_factory=dict)


@dataclass
class GridTargetBook:
    """某根 K 线收盘后的目标挂单簿与生命周期诊断。"""

    orders: list[GridOrder] = field(default_factory=list)
    cancel_keys: list[str] = field(default_factory=list)
    inventory_pressure: float = 0.0
    crowded_side: str | None = None
    max_layers: int = 0
    spacing: float = 0.0
    dynamic_spacing: bool = False
    trend_capped: bool = False

    def to_target_book(self) -> TargetBook:
        """转换为领域层 TargetBook（买卖目标价列表 + 库存压力）。"""
        return TargetBook(
            buy_targets=[o.price for o in self.orders if o.side == "long"],
            sell_targets=[o.price for o in self.orders if o.side == "short"],
            inventory_pressure=self.inventory_pressure,
        )


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def spacing_multiplier(
    atr_rank: float,
    *,
    widen: float = 0.5,
    mid_rank: float = 0.5,
) -> float:
    """ATR 分位越高间距越宽：rank<=mid 时为 1.0，rank=1 时为 1+widen。

    仅在动态间距开关打开时由调用方使用；默认关闭时不调用或直接返回 1.0。
    """
    rank = _clamp(float(atr_rank or 0.0), 0.0, 1.0)
    if rank <= mid_rank:
        return 1.0
    ratio = (rank - mid_rank) / max(1e-9, 1.0 - mid_rank)
    return 1.0 + float(widen) * ratio


def dynamic_grid_spacing(
    base_spacing: float,
    atr: float,
    atr_rank: float,
    *,
    enabled: bool = False,
    widen: float = 0.5,
    realized_vol: float | None = None,
    vol_baseline: float | None = None,
) -> float:
    """动态网格间距；关闭、ATR 无效或基准间距非正时原样返回。

    可选叠加已实现波动率相对基准的放大（``realized_vol/vol_baseline``），
    基准缺失时只用 ATR 分位。
    """
    if not enabled or base_spacing <= 0 or atr <= 0:
        return base_spacing
    mult = spacing_multiplier(atr_rank, widen=widen)
    if realized_vol is not None and vol_baseline and vol_baseline > 0:
        vol_ratio = _clamp(float(realized_vol) / float(vol_baseline), 1.0, 3.0)
        mult *= 1.0 + 0.25 * (vol_ratio - 1.0)
    return base_spacing * mult


def strong_trend(
    adx: float,
    slope: float,
    *,
    adx_threshold: float = 25.0,
    slope_threshold: float = 0.5,
) -> bool:
    """单边强趋势判定：ADX 与归一化斜率同时超过阈值。"""
    return float(adx or 0.0) >= adx_threshold and abs(float(slope or 0.0)) >= slope_threshold


def trend_layer_cap(
    base_levels: int,
    adx: float,
    slope: float,
    *,
    enabled: bool = False,
    adx_threshold: float = 25.0,
    slope_threshold: float = 0.5,
    trend_max_levels: int = 1,
) -> tuple[int, bool]:
    """强趋势时限制网格最大层数；关闭或非强趋势时返回原层数。"""
    base = max(1, int(base_levels))
    if not enabled or not strong_trend(
        adx, slope, adx_threshold=adx_threshold, slope_threshold=slope_threshold
    ):
        return base, False
    return max(1, min(base, int(trend_max_levels))), True


def counter_trend_blocked(
    direction: int,
    adx: float,
    slope: float,
    *,
    enabled: bool = False,
    adx_threshold: float = 25.0,
    slope_threshold: float = 0.5,
) -> bool:
    """强趋势中阻止逆势挂单（上升趋势中的卖出层/下降趋势中的买入层）。

    网格低买高卖本质是逆势挂单；强趋势下逆势层容易形成单边库存，因此可显式停止。
    """
    if not enabled:
        return False
    if not strong_trend(adx, slope, adx_threshold=adx_threshold,
                       slope_threshold=slope_threshold):
        return False
    # direction=1 买入；上升趋势(slope>0)中的买入是顺势，下降趋势中的买入是逆势。
    if direction == 1:
        return slope < 0
    if direction == -1:
        return slope > 0
    return False


def inventory_pressure(
    long_volume: float,
    short_volume: float,
    total_layers: int,
    unit_volume: float,
) -> float:
    """库存压力：多空净暴露 / 网格总容量（层数×单手数量）。

    净暴露取绝对值，因此无论拥挤在多还是空侧，超阈值都应收紧新层。
    """
    net = abs(float(long_volume or 0.0) - float(short_volume or 0.0))
    capacity = max(int(total_layers) * float(unit_volume or 0.0), 1e-12)
    return net / capacity


def crowded_side(long_volume: float, short_volume: float) -> str | None:
    """返回当前库存拥挤方向（"long"/"short"）；两侧相等或无持仓时为 None。"""
    long_v = float(long_volume or 0.0)
    short_v = float(short_volume or 0.0)
    if long_v > short_v:
        return "long"
    if short_v > long_v:
        return "short"
    return None


def apply_inventory_cap(
    orders: list[GridOrder],
    pressure: float,
    threshold: float,
    crowded: str | None,
    *,
    max_crowded_layers: int = 1,
) -> tuple[list[GridOrder], list[str]]:
    """库存压力超阈值时收紧拥挤侧新层，并把被移除的旧层键加入撤销列表。

    返回 ``(保留的订单, 应撤销的 grid_key)``。阈值 <=0 表示关闭，原样返回。
    """
    if threshold <= 0 or pressure <= threshold or crowded is None:
        return list(orders), []
    kept: list[GridOrder] = []
    removed_keys: list[str] = []
    crowded_levels = 0
    for order in sorted(orders, key=lambda o: (o.side != crowded, o.level)):
        if order.side == crowded:
            crowded_levels += 1
            if crowded_levels > max(1, int(max_crowded_layers)):
                removed_keys.append(order.grid_key)
                continue
        kept.append(order)
    return kept, removed_keys


def reconcile_target_book(
    existing_keys: Sequence[str],
    desired_orders: Sequence[GridOrder],
) -> tuple[list[GridOrder], list[str]]:
    """目标簿对账：返回需要新增的订单与需要撤销的旧挂单键。

    - 已存在且仍在目标簿中的 grid_key 保留（不重复发单）；
    - 目标簿中不存在的旧键应撤销（过时挂单）；
    - 目标簿中新出现的键为待新增。
    """
    desired_map = {o.grid_key: o for o in desired_orders}
    existing = set(existing_keys or ())
    cancel_keys = [key for key in existing if key not in desired_map]
    add_orders = [o for key, o in desired_map.items() if key not in existing]
    return add_orders, cancel_keys


def build_grid_book(
    *,
    center: float,
    spacing: float,
    levels: int,
    price: float,
    atr: float,
    atr_rank: float,
    adx: float,
    slope: float,
    long_volume: float = 0.0,
    short_volume: float = 0.0,
    unit_volume: float = 1.0,
    existing_keys: Sequence[str] = (),
    dynamic_spacing_enabled: bool = False,
    trend_cap_enabled: bool = False,
    inventory_threshold: float = 0.0,
    trend_max_levels: int = 1,
    inventory_max_crowded_layers: int = 1,
    block_counter_trend: bool = False,
) -> GridTargetBook:
    """生成一根 K 线的目标网格簿，并完成间距/限层/库存/对账。

    所有增强开关默认关闭：此时 spacing、levels 与基础网格价格公式和旧实现一致，
    仅额外做目标簿对账（existing_keys 为空时无撤销）。
    """
    base_spacing = spacing
    spacing = dynamic_grid_spacing(
        spacing, atr, atr_rank, enabled=dynamic_spacing_enabled
    )
    dynamic_used = dynamic_spacing_enabled and abs(spacing - base_spacing) > 1e-12
    effective_levels, trend_capped = trend_layer_cap(
        levels, adx, slope, enabled=trend_cap_enabled,
        trend_max_levels=trend_max_levels,
    )
    pressure = inventory_pressure(
        long_volume, short_volume, effective_levels * 2, unit_volume
    )
    crowded = crowded_side(long_volume, short_volume)

    orders: list[GridOrder] = []
    for level in range(1, effective_levels + 1):
        for direction in (1, -1):
            limit = center - direction * spacing * level
            # 与 AdaptiveStrategy 相同的无效价位过滤。
            if limit <= 0:
                continue
            if direction == 1 and limit >= price:
                continue
            if direction == -1 and limit <= price:
                continue
            if block_counter_trend and counter_trend_blocked(
                direction, adx, slope, enabled=True
            ):
                continue
            side = "long" if direction == 1 else "short"
            orders.append(GridOrder(
                grid_key=f"{direction}:{level}", side=side,
                price=limit, level=level,
                metadata={"grid_center": center, "grid_spacing": spacing},
            ))

    # 库存压力超阈值：收紧拥挤侧新层，并把被剔除的键标记为撤销。
    orders, inventory_cancels = apply_inventory_cap(
        orders, pressure, inventory_threshold, crowded,
        max_crowded_layers=inventory_max_crowded_layers,
    )

    add_orders, reconcile_cancels = reconcile_target_book(existing_keys, orders)
    cancel_keys = list(dict.fromkeys(inventory_cancels + reconcile_cancels))
    return GridTargetBook(
        orders=orders,
        cancel_keys=cancel_keys,
        inventory_pressure=pressure,
        crowded_side=crowded,
        max_layers=effective_levels,
        spacing=spacing,
        dynamic_spacing=dynamic_used,
        trend_capped=trend_capped,
    )


__all__ = [
    "GridPlanner",
    "GridOrder",
    "GridTargetBook",
    "spacing_multiplier",
    "dynamic_grid_spacing",
    "strong_trend",
    "trend_layer_cap",
    "counter_trend_blocked",
    "inventory_pressure",
    "crowded_side",
    "apply_inventory_cap",
    "reconcile_target_book",
    "build_grid_book",
]
