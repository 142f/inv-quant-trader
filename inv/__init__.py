"""量化研究与回测系统（inv-quant-trader）

目录结构:
    domain/         领域模型、枚举、协议与配置
    strategy/       策略框架与 v0.1 主干策略（动量、海龟；突破暂留对照）
    backtest/       严格时间序列回测引擎、参数优化器、Walk-Forward 验证
    pipeline/       标准化阶段流水线（数据加载→信号→回测→评估→报告）
    cli.py          统一命令行入口（python -m inv ...）
    doctor.py       环境自检
    paths.py        工程根目录与外部行情目录解析
    交易会话.py / 实盘适配.py / 仓位风控.py / 组合验证.py / 研究基准.py / 历史行情.py / 执行状态库.py
                    纸面与实盘执行、风险预算、组合复核及历史行情读取

核心原则：
    1. 禁止未来数据 —— 每步仅使用已闭合 K 线
    2. 严格时间推进 —— 当前时间点已有数据 → 计算 → 信号 → 执行 → 推进
    3. Stage 标准化 —— 每个阶段职责独立，输入输出统一
    4. 参数实验 —— 20+ 组参数组合，Walk-Forward 验证
"""

__version__ = "2.1.0"

# 领域层（核心）
from inv.domain import (
    Bar, Tick, Signal, SignalType,
    Trade, PerformanceMetrics, BacktestResult,
    SymbolSpec, OrderCommand, StrategyDecision,
    RiskDecision, CommandResult,
    StrategySettings, RiskSettings,
    BrokerProtocol, DataProviderProtocol,
    StrategyProtocol, PipelineStageProtocol,
)

# 策略（v0.1 主干：momentum + turtle，breakout 暂留对照）
from inv.strategy import (
    BaseStrategy, StrategyManager,
    MomentumStrategy, BreakoutStrategy,
    DonchianTurtleStrategy,
)

# 回测
from inv.backtest import (
    BacktestEngine, ParameterOptimizer,
    WalkForwardOptimizer, ParameterGrid,
    OptimizationResult, find_best_params, params_summary,
    calculate_metrics, BacktestReporter,
)

# Pipeline
from inv.pipeline import (
    PipelineRunner,
    DataLoadingStage, StrategySignalStage,
    BacktestExecutionStage, PerformanceEvaluationStage,
    ReportGenerationStage,
)

__all__ = [
    # 领域
    "Bar", "Tick", "Signal", "SignalType",
    "Trade", "PerformanceMetrics", "BacktestResult",
    "SymbolSpec", "OrderCommand", "StrategyDecision",
    "RiskDecision", "CommandResult",
    "StrategySettings", "RiskSettings",
    "BrokerProtocol", "DataProviderProtocol",
    "StrategyProtocol", "PipelineStageProtocol",
    # 策略
    "BaseStrategy", "StrategyManager",
    "MomentumStrategy", "BreakoutStrategy",
    "DonchianTurtleStrategy",
    # 回测
    "BacktestEngine", "ParameterOptimizer",
    "WalkForwardOptimizer", "ParameterGrid",
    "OptimizationResult", "find_best_params", "params_summary",
    "calculate_metrics", "BacktestReporter",
    # Pipeline
    "PipelineRunner",
    "DataLoadingStage", "StrategySignalStage",
    "BacktestExecutionStage", "PerformanceEvaluationStage",
    "ReportGenerationStage",
]