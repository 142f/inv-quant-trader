"""策略框架：基础类、管理器与 v0.1 主干策略实现。

主干保留 momentum + turtle（过渡期暂留 breakout 做对照）；
其余策略（行情自适应/均值回归/网格规划）已归档至 archive/inv/strategy/。
"""

from .base import BaseStrategy
from .factory import (
    TRADING_FAMILIES,
    build_strategy,
    strategy_features,
    trading_settings,
    turtle_parameters,
)
from .manager import StrategyManager
from .momentum import MomentumStrategy
from .breakout import BreakoutStrategy
from .turtle import DonchianTurtleStrategy, donchian_features

__all__ = [
    "BaseStrategy", "StrategyManager",
    "MomentumStrategy", "BreakoutStrategy",
    "DonchianTurtleStrategy", "donchian_features",
    "TRADING_FAMILIES", "build_strategy",
    "strategy_features", "trading_settings", "turtle_parameters",
]
