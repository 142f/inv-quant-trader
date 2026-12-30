"""共同账户组合回放：按解析后的资金权重分配预算，共享保证金与组合风控逐根评估。

口径与实盘组合对齐：
- 权重优先级：显式 ``weights`` > ``config.portfolio_weights``（未传 config 时默认读取
  仓库根 ``config/公开运行配置.json``）> 按实际存在的 selections 资产等权；权重和≤1，
  未分配权重及未启用品种的预算保持现金。
- 资产集合默认取 selections 中存在的资产；传入 config（或默认公开配置）时以
  ``config.symbols`` 作为白名单过滤（例如 ETH 已移出运行品种，默认不再回放）。
- 每个启用品种的资金桶 = ``initial_equity × 权重``；组合层面按各会话 gross 汇总评估
  总名义敞口与近似共享保证金（``gross / max_leverage``），触发维持保证金时对全组合
  强制平仓并记录组合强平事件；组合回撤/当日亏损按账户总权益（含闲置现金）评估。
"""
from dataclasses import asdict, replace
import heapq
import json
from pathlib import Path

from inv.backtest.engine import BacktestEngine
from inv.backtest.metrics import calculate_metrics, _max_drawdown
from inv.domain.settings import StrategySettings
from inv.paths import project_root
from inv.strategy.行情自适应 import AdaptiveStrategy, causal_features
from inv.交易会话 import TradingSession
from inv.仓位风控 import RiskPolicy, RiskState


# 仓库根公开运行配置（与实盘/交易运行使用同一份品种白名单与组合权重）。
DEFAULT_CONFIG_PATH = project_root() / "config" / "公开运行配置.json"


def _load_config(config):
    """把 config 参数归一化为 dict；None 时尽力读取默认公开配置，失败则返回 None。

    支持传入 dict、JSON 文件路径（str/Path）。默认配置不存在或无法解析时不抛异常，
    回退到“按 selections 等权”，保证离线研究脚本在缺少配置文件时仍可运行。
    """
    if config is None:
        try:
            return json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if isinstance(config, (str, Path)):
        return json.loads(Path(config).read_text(encoding="utf-8"))
    if isinstance(config, dict):
        return config
    raise TypeError("config 必须是 dict、JSON 文件路径或 None")


def _config_symbols(config):
    """返回配置中的品种白名单；配置缺失或非法时返回 None（表示不过滤）。"""
    if not isinstance(config, dict):
        return None
    symbols = config.get("symbols")
    if isinstance(symbols, dict) and symbols:
        return list(symbols.keys())
    return None


def _validate_weights(raw, allowed_symbols):
    """校验权重映射：数值在 [0,1]、总和≤1；allowed_symbols 非空时拒绝白名单外品种。

    白名单内缺失的品种按 0 权重处理（其预算保留为现金），不强制要求调用方传齐全部
    运行品种，以兼容只研究部分资产的离线脚本。
    """
    if not isinstance(raw, dict):
        raise ValueError("组合权重必须是映射（dict）")
    if allowed_symbols is not None:
        extra = sorted(set(raw) - set(allowed_symbols))
        if extra:
            raise ValueError(f"组合权重包含运行配置未启用的品种：{extra}")
    weights = {}
    for asset, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"品种 {asset} 的组合权重必须是数值")
        weight = float(value)
        if not 0.0 <= weight <= 1.0:
            raise ValueError(f"品种 {asset} 的组合权重必须在 [0,1] 内")
        weights[asset] = weight
    total = sum(weights.values())
    if total > 1.0 + 1e-9:
        raise ValueError(f"组合权重之和不得超过 1，当前为 {total:.6f}")
    return weights


def _resolve_weights(*, explicit, config, selections, tradeable, allowed_symbols):
    """按 显式 weights > 配置 portfolio_weights > selections 等权 的优先级解析权重。

    返回 ``(weights, source)``：weights 覆盖白名单/权重来源中的全部品种（缺失补 0），
    等权回退时仅覆盖实际入选且通过白名单的资产。
    """
    if explicit is not None:
        source = "explicit"
        raw = explicit
        weights = _validate_weights(raw, allowed_symbols)
        # 显式权重未覆盖的白名单品种按 0 处理，避免 KeyError。
        for asset in allowed_symbols or ():
            weights.setdefault(asset, 0.0)
        return weights, source

    if isinstance(config, dict) and isinstance(config.get("portfolio_weights"), dict):
        source = "config"
        weights = _validate_weights(config["portfolio_weights"], allowed_symbols)
        for asset in allowed_symbols or ():
            weights.setdefault(asset, 0.0)
        return weights, source

    # 缺省：按实际存在且通过白名单过滤的 selections 资产等权，总和为 1。
    source = "equal"
    if not tradeable:
        return {}, source
    each = 1.0 / len(tradeable)
    return {asset: each for asset in tradeable}, source


def portfolio_replay(history, selections, *, start_time, end_time, spec_factory, cost_factory,
                     weights=None, config=None, initial_equity=5000.0, risk_policy=None):
    """共同账户组合回放。

    参数:
        history: ``{(asset, timeframe): (bars, meta)}`` 行情字典。
        selections: ``{asset: {"timeframe", "family", "params"}}`` 选中策略映射。
        start_time/end_time: 回放时间区间（Unix 秒）。
        spec_factory/cost_factory: 品种规格与成本参数工厂，签名与研究脚本一致。
        weights: 显式组合权重 ``{asset: float}``，优先级最高；和≤1，未分配为现金。
        config: 运行配置 dict/路径；为 None 时读取仓库根公开配置。用于 symbols 白名单
            过滤与 portfolio_weights 默认权重。
        initial_equity: 共同账户初始权益（默认 5000，兼容旧硬编码）。
        risk_policy: 组合与各会话共用的风控策略；默认 ``RiskPolicy()``，实盘可传入
            由 ``config["risk"]`` 构造的策略。

    返回字典保留旧键（initial_equity/final_equity/total_return/metrics/
    liquidation_count/max_gross_leverage/risk_halted/asset_budget/selected/
    daily_equity/method），其中 ``asset_budget`` 由旧的标量改为每资产预算 dict；
    新增 ``budget_per_asset``、``weights``、``cash_weight``、
    ``shared_margin_peak``、``shared_margin_notional_peak``、
    ``portfolio_liquidation_count``、``portfolio_events``、``policy``。
    """
    initial = float(initial_equity)
    policy = risk_policy or RiskPolicy()

    effective_config = _load_config(config)
    allowed_symbols = _config_symbols(effective_config)
    selected_assets = list(selections.keys())
    # 资产集合默认取 selections 中存在的资产；配置白名单存在时过滤（ETH 等被移出）。
    tradeable = [
        asset for asset in selected_assets
        if allowed_symbols is None or asset in allowed_symbols
    ]

    resolved_weights, weight_source = _resolve_weights(
        explicit=weights,
        config=effective_config,
        selections=selections,
        tradeable=tradeable,
        allowed_symbols=allowed_symbols,
    )

    # 每资产预算（含未启用品种的权重，其预算保留为现金）。
    asset_budget = {
        asset: initial * float(weight)
        for asset, weight in resolved_weights.items()
    }

    sessions = {}
    session_budget = {}
    heap = []
    # 闲置现金：初始权益先全部计入，创建会话时扣减该会话预算；未启用/未分配部分留存。
    idle = initial
    for asset in tradeable:
        choice = selections.get(asset)
        budget = asset_budget.get(asset, 0.0)
        if not choice or budget <= 0:
            # 无选中策略或权重为 0：预算不建立会话，继续作为现金。
            continue
        source, _ = history[(asset, choice["timeframe"])]
        start = next((i for i, b in enumerate(source) if b.timestamp >= start_time), len(source))
        end = next((i for i, b in enumerate(source) if b.timestamp > end_time), len(source))
        warm = max(0, start - 200)
        bars = source[warm:end]
        params = choice["params"]
        settings = StrategySettings(
            asset, 42,
            entry_threshold=params["entry"],
            stop_loss_atr=params["stop"],
            take_profit_atr=params["stop"] * 2,
        )
        strategy = AdaptiveStrategy(
            choice["family"], asset, choice["family"],
            features=causal_features(bars), params=params,
        )
        session = TradingSession(
            BacktestEngine(
                initial_equity=budget,
                risk_policy=policy,
                **cost_factory(asset),
            ),
            strategy, settings, spec_factory(asset), warmup=start - warm,
        )
        for bar in bars[:start - warm]:
            session.on_bar(bar)
        sessions[asset] = session
        session_budget[asset] = budget
        idle -= budget
        for bar in bars[start - warm:]:
            heapq.heappush(heap, (bar.timestamp, asset, bar))

    risk = RiskState(initial, initial)
    daily = {}
    curve = [initial]
    maximum_gross = 0.0
    shared_margin_peak = 0.0
    shared_margin_notional_peak = 0.0
    portfolio_liquidations = 0
    portfolio_events = []
    portfolio_halted = False

    while heap:
        timestamp, asset, bar = heapq.heappop(heap)
        session = sessions[asset]
        session.on_bar(bar)

        total = idle + sum(
            s.value(s.bars[-1].close) if s.bars else session_budget.get(name, initial)
            for name, s in sessions.items()
        )
        gross = sum(
            s.gross(s.bars[-1].close) if s.bars else 0.0
            for s in sessions.values()
        )
        maximum_gross = max(maximum_gross, gross / max(total, 1e-12))

        # 近似共享保证金：名义敞口 / 最大杠杆；与单会话口径一致（margin=gross/max_leverage）。
        margin_notional = gross / policy.max_leverage if gross > 0 else 0.0
        margin_usage = margin_notional / max(total, 1e-12)
        shared_margin_peak = max(shared_margin_peak, margin_usage)
        shared_margin_notional_peak = max(shared_margin_notional_peak, margin_notional)

        # 组合维持保证金：账户总权益不足以覆盖共享保证金的维持比例时，全组合强平并停机。
        margin_breach = (
            gross > 0
            and total <= margin_notional * policy.maintenance_margin
        )
        allowed = (
            risk.assess(total, timestamp, policy)
            and gross <= total * policy.max_portfolio_exposure
            and not margin_breach
        )

        if margin_breach and not portfolio_halted:
            # 组合级共享保证金触发：对仍持有头寸的会话按当前收盘价强制平仓，
            # 避免各会话按各自权益分别判定而低估跨品种共享保证金占用。
            for name, s in sessions.items():
                for position in list(s.positions):
                    s.close(position, bar.close, timestamp, "组合共享保证金强平")
                s.risk.halted = True
                s.risk.reason = "组合共享保证金触发"
                s.pending = []
            portfolio_liquidations += 1
            portfolio_halted = True
            risk.halted = True
            risk.reason = "组合共享保证金触发"
            portfolio_events.append({
                "timestamp": timestamp,
                "reason": "组合共享保证金强平",
                "total_equity": total,
                "gross_notional": gross,
                "margin_notional": margin_notional,
                "assets": list(sessions.keys()),
            })

        if not allowed:
            # 非同时开市的资产在各自下一可交易时点退出，不用陈旧报价伪造成交。
            for s in sessions.values():
                s.risk.halted = True
                if not s.risk.reason:
                    s.risk.reason = "组合风险预算触发"
                s.pending = []

        daily[int(timestamp // 86400)] = total
        curve.append(total)

    trades = []
    liquidations = 0
    final = idle
    for session in sessions.values():
        result = session.result()
        trades.extend(result.trades)
        final += result.diagnostics["final_equity"]
        liquidations += result.diagnostics["liquidation_count"]

    if daily:
        daily[max(daily)] = final
    daily_curve = [initial]
    if daily:
        for day in range(min(daily), max(daily) + 1):
            daily_curve.append(daily.get(day, daily_curve[-1]))

    metrics = calculate_metrics(daily_curve, trades, periods_per_year=365)
    dd = _max_drawdown(curve + [final])
    metrics = replace(
        metrics,
        max_drawdown=dd,
        calmar_ratio=metrics.annualized_return / dd if dd else 0,
    )

    allocated_weight = sum(
        resolved_weights.get(name, 0.0) for name in sessions
    )
    cash_weight = max(0.0, 1.0 - allocated_weight)

    method = (
        f"共同账户初始权益 {initial:g}，权重来源={weight_source}；"
        "每资产资金桶=初始权益×权重，未分配权重及未启用品种预算保持现金；"
        "逐根汇总各会话名义敞口评估组合杠杆（上限 max_portfolio_exposure），"
        "并按 gross/max_leverage 近似共享保证金，触发 maintenance_margin 时全组合"
        "强制平仓并记录组合强平事件；组合回撤与当日亏损按账户总权益（含闲置现金）评估，"
        "与实盘组合资金/风控口径一致。"
    )

    return dict(
        initial_equity=initial,
        final_equity=final,
        total_return=final / initial - 1 if initial > 0 else 0.0,
        metrics=asdict(metrics),
        liquidation_count=liquidations,
        max_gross_leverage=maximum_gross,
        risk_halted=risk.halted,
        # 旧字段名保留，但由标量（initial/3）改为每资产预算 dict；
        # budget_per_asset 为同一映射的语义化别名。
        asset_budget=dict(asset_budget),
        budget_per_asset=dict(asset_budget),
        weights=dict(resolved_weights),
        cash_weight=cash_weight,
        shared_margin_peak=shared_margin_peak,
        shared_margin_notional_peak=shared_margin_notional_peak,
        portfolio_liquidation_count=portfolio_liquidations,
        portfolio_events=portfolio_events,
        policy=asdict(policy),
        selected=selections,
        daily_equity=daily,
        method=method,
    )
