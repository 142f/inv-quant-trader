"""v0.1 主干策略工厂：momentum + turtle（过渡期暂留 breakout 做 A/B 对照）。

所有入口（交易运行 / 策略研究 / 组合验证）统一通过本模块构造策略与设置，
避免各自重复实现参数映射；归档策略不在此注册。
"""

from __future__ import annotations

from typing import Any

from inv.domain.settings import StrategySettings
from inv.strategy.breakout import BreakoutStrategy
from inv.strategy.momentum import MomentumStrategy
from inv.strategy.turtle import DonchianTurtleStrategy, donchian_features

# v0.1 主干策略家族：动量、海龟唐奇安；breakout 暂留作固定止盈 A/B 对照。
TRADING_FAMILIES = ("momentum", "turtle", "breakout")

# 透传给 StrategySettings 的直通参数键（提供即生效）
_SETTINGS_PASSTHROUGH = (
    "lookback_period",
    "exit_threshold",
    "atr_period",
    "breakout_lookback",
    "breakout_confirmation_bars",
    "breakout_atr_mult",
    "breakout_take_profit_mult",
    "entry_threshold",
    "stop_loss_atr",
    "take_profit_atr",
)


def _value(values: dict[str, Any], key: str, default: Any, caster):
    """读取配置值：None 或空白字符串回退默认值，非法数值抛中文错误。"""
    raw = values.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        return caster(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"策略参数 {key} 非法：{raw!r}") from exc


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def turtle_parameters(params: dict[str, Any] | None) -> dict[str, Any]:
    """从参数映射读取海龟参数；缺省沿用研究默认值 20/10、2×ATR。"""
    values = dict(params or {})
    stop_atr = values.get("stop_atr", values.get("stop"))
    return dict(
        entry_n=_value(values, "entry_n", 20, int),
        exit_n=_value(values, "exit_n", 10, int),
        stop_atr=_value({"stop_atr": stop_atr}, "stop_atr", 2.0, float),
        use_trend_filter=_as_bool(values.get("use_trend_filter", False)),
        max_atr_rank=_value(values, "max_atr_rank", 1.0, float),
    )


def trading_settings(
    family: str,
    symbol: str,
    magic: int,
    params: dict[str, Any] | None = None,
) -> StrategySettings:
    """按家族把统一参数字典映射为 StrategySettings（缺省保持旧默认值）。"""
    if family not in TRADING_FAMILIES:
        raise ValueError(
            f"未知策略家族：{family}；v0.1 主干仅支持 {'、'.join(TRADING_FAMILIES)}"
        )
    values = dict(params or {})
    entry = _value(values, "entry", values.get("entry_threshold", 1.5), float)
    stop = _value(values, "stop", values.get("stop_loss_atr", 3.0), float)
    take_profit = _value(values, "take_profit_atr", stop * 2, float)
    kwargs: dict[str, Any] = dict(
        entry_threshold=entry,
        stop_loss_atr=stop,
        take_profit_atr=take_profit,
    )
    for key in _SETTINGS_PASSTHROUGH:
        if key in values and values[key] is not None:
            kwargs[key] = values[key]
    # breakout_take_profit_mult 显式设为 None（JSON null）表示关闭固定止盈，
    # 必须原样透传，不能被上面的「忽略 None」规则跳过而回落为默认 2.0。
    if "breakout_take_profit_mult" in values:
        raw_tp = values["breakout_take_profit_mult"]
        if isinstance(raw_tp, str) and not raw_tp.strip():
            raw_tp = None
        kwargs["breakout_take_profit_mult"] = raw_tp
    return StrategySettings(symbol, magic, **kwargs)


def strategy_features(
    family: str,
    bars: list[Any],
    params: dict[str, Any] | None = None,
) -> list[dict[str, float]] | None:
    """预计算因果特征：海龟使用唐奇安通道特征，momentum/breakout 直接读 K 线。"""
    if family == "turtle":
        values = turtle_parameters(params)
        return donchian_features(bars, entry_n=values["entry_n"], exit_n=values["exit_n"])
    return None


def build_strategy(
    family: str,
    symbol: str,
    *,
    features: list[dict[str, float]] | None = None,
    params: dict[str, Any] | None = None,
):
    """按家族构造策略实例；未知家族给出中文错误，不做静默回退。"""
    if family == "turtle":
        return DonchianTurtleStrategy(
            "turtle", symbol, features=features, **turtle_parameters(params)
        )
    if family == "momentum":
        return MomentumStrategy("momentum", symbol)
    if family == "breakout":
        return BreakoutStrategy("breakout", symbol)
    raise ValueError(
        f"未知策略家族：{family}；v0.1 主干仅支持 {'、'.join(TRADING_FAMILIES)}"
    )


__all__ = [
    "TRADING_FAMILIES",
    "turtle_parameters",
    "trading_settings",
    "strategy_features",
    "build_strategy",
]
