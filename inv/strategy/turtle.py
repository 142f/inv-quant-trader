"""海龟唐奇安通道突破策略：研究脚本与交易引擎共用的唯一实现。

特征仅使用已收盘 K 线，通道计算通过 shift(1) 排除当根 K 线。
"""
from __future__ import annotations

from typing import Any

import pandas as pd

from inv.domain.models import Signal, SignalType
from inv.strategy.base import BaseStrategy


def donchian_features(
    bars: list[Any],
    *,
    entry_n: int = 20,
    exit_n: int = 10,
    atr_n: int = 20,
    slow_ema_n: int = 100,
) -> list[dict[str, float]]:
    """向量化预计算严格因果唐奇安通道、ATR 与慢速 EMA 特征（均含 shift(1) 防未来函数）。"""
    frame = pd.DataFrame(
        [(b.open, b.high, b.low, b.close) for b in bars],
        columns=["open", "high", "low", "close"],
    )
    h, l, c = frame["high"], frame["low"], frame["close"]
    tr = pd.concat(
        [h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr = tr.rolling(atr_n, min_periods=atr_n).mean()
    slow_ema = c.ewm(span=slow_ema_n, adjust=False, min_periods=slow_ema_n).mean()
    out = pd.DataFrame(
        {
            "entry_upper": h.shift(1).rolling(entry_n, min_periods=entry_n).max(),
            "entry_lower": l.shift(1).rolling(entry_n, min_periods=entry_n).min(),
            "exit_upper": h.shift(1).rolling(exit_n, min_periods=exit_n).max(),
            "exit_lower": l.shift(1).rolling(exit_n, min_periods=exit_n).min(),
            "atr": atr,
            "atr_rank": atr.rolling(100, min_periods=30).rank(pct=True),
            "slow_ema": slow_ema,
        }
    )
    return out.fillna(0.0).to_dict("records")


class DonchianTurtleStrategy(BaseStrategy):
    """海龟唐奇安通道突破策略：非对称通道 + ATR 吊灯止损 + 可选趋势/波动过滤。"""

    def __init__(
        self,
        strategy_id: str,
        symbol: str,
        *,
        entry_n: int = 20,
        exit_n: int = 10,
        stop_atr: float = 2.0,
        use_trend_filter: bool = False,
        max_atr_rank: float = 1.0,
        features: list[dict[str, float]] | None = None,
    ) -> None:
        super().__init__(strategy_id, symbol)
        self.family = "turtle"
        self.entry_n = entry_n
        self.exit_n = exit_n
        self.stop_atr = stop_atr
        self.use_trend_filter = use_trend_filter
        self.max_atr_rank = max_atr_rank
        self.features = features
        self._peak = 0.0
        self._trough = float("inf")

    def reset_state(self) -> None:
        super().reset_state()
        self._peak = 0.0
        self._trough = float("inf")

    def compute_signals(self, bars, current_index, settings):
        warmup = max(self.entry_n, self.exit_n, 20) + 1
        if current_index < warmup:
            return self._hold_signal(bars, current_index, self.strategy_id)

        f = (
            self.features[current_index]
            if self.features is not None
            else donchian_features(
                bars[max(0, current_index - 180) : current_index + 1],
                entry_n=self.entry_n,
                exit_n=self.exit_n,
            )[-1]
        )
        bar = bars[current_index]
        price, atr = float(bar.close), float(f["atr"])
        if atr <= 0 or f["entry_upper"] <= 0:
            return self._hold_signal(bars, current_index, self.strategy_id)

        ts = self._get_timestamp(bars, current_index)
        pos = self.state.position
        meta = {
            "strategy": self.strategy_id,
            "entry_n": self.entry_n,
            "exit_n": self.exit_n,
            "trend_filter": self.use_trend_filter,
            "atr": atr,
        }

        # 持仓管理：先更新极值，再判断反向通道离场或 ATR 吊灯移动止损
        if pos > 0:
            self._peak = max(self._peak or price, float(bar.high))
            trail = self._peak - self.stop_atr * atr
            if price < f["exit_lower"] or price <= trail:
                self._peak = 0.0
                return [Signal(ts, self.symbol, SignalType.CLOSE_LONG, metadata=meta)]
        elif pos < 0:
            self._trough = min(self._trough if self._trough < float("inf") else price, float(bar.low))
            trail = self._trough + self.stop_atr * atr
            if price > f["exit_upper"] or price >= trail:
                self._trough = float("inf")
                return [Signal(ts, self.symbol, SignalType.CLOSE_SHORT, metadata=meta)]

        # 极端波动保护（增强版可跳过 atr_rank 接近 1.0 的恐慌尖峰）
        if f["atr_rank"] >= self.max_atr_rank:
            return self._hold_signal(bars, current_index, self.strategy_id)

        # 入场信号：价格严格突破过去 entry_n 根最高/最低价
        direction = 1 if price > f["entry_upper"] else (-1 if price < f["entry_lower"] else 0)
        if direction and self.use_trend_filter and f["slow_ema"] > 0:
            if (direction == 1 and price <= f["slow_ema"]) or (direction == -1 and price >= f["slow_ema"]):
                direction = 0

        if direction and pos * direction <= 0:
            if direction > 0:
                self._peak = float(bar.high)
                self._trough = float("inf")
            else:
                self._trough = float(bar.low)
                self._peak = 0.0
            return [
                Signal(
                    ts,
                    self.symbol,
                    SignalType.BUY if direction == 1 else SignalType.SELL,
                    price=price,
                    stop_loss=price - direction * atr * self.stop_atr,
                    take_profit=None,  # 不设固定止盈，交由反向通道/移动止损跟踪趋势
                    confidence=0.85 if self.use_trend_filter else 0.8,
                    metadata=meta,
                )
            ]
        return self._hold_signal(bars, current_index, self.strategy_id)


__all__ = ["DonchianTurtleStrategy", "donchian_features"]
