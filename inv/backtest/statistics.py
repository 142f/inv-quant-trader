"""策略回测的统计显著性检验（纯 numpy + 标准库实现，不依赖 scipy）。

包含：
- 单样本 t 检验（双侧 p 值，Student-t 分布通过正则化不完全贝塔函数计算）
- 非参数 bootstrap 均值置信区间
- 交易盈亏符号置换检验（蒙特卡洛）
- 概率夏普比率 PSR 与通缩夏普比率 DSR
- Benjamini-Hochberg 多重检验校正
- 一站式显著性评估 evaluate_significance

边界约定：空序列、零方差、样本不足、trials<=1 等情况均不抛异常，
返回可序列化的保守结果（p=1.0 或等价的“无显著性”结论）。
"""

from __future__ import annotations

import math
from collections import namedtuple
from typing import Callable, Sequence

import numpy as np


# 轻量结果结构：同时支持属性访问与元组解包，兼容 (t, p) 这类调用习惯。
TTestResult = namedtuple("TTestResult", ["t_statistic", "p_value", "n_obs", "degrees_of_freedom"])
ConfidenceInterval = namedtuple("ConfidenceInterval", ["lower", "upper"])

# 显著性判定的默认阈值（仅收紧、不放宽既有验收）。
DEFAULT_ALPHA = 0.05
DEFAULT_DSR_THRESHOLD = 0.95
EULER_MASCHERONI = 0.5772156649015329


def _finite_array(values) -> np.ndarray:
    """转为一维 float 数组并剔除 NaN/Inf；空输入返回长度 0 的数组。"""
    array = np.asarray(list(values), dtype=float).ravel()
    if array.size == 0:
        return array
    return array[np.isfinite(array)]


def _betacf(a: float, b: float, x: float) -> float:
    """不完全贝塔函数连分式（Numerical Recipes 实现）。"""
    max_iter = 200
    eps = 3.0e-14
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _regularized_beta(x: float, a: float, b: float) -> float:
    """正则化不完全贝塔函数 I_x(a,b)。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    # 注意：这里是 1/B(a,b) 的对数（lgamma(a+b)-lgamma(a)-lgamma(b)），
    # 与 x^a(1-x)^b 相乘得到正则化贝塔的前置因子。
    log_beta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    bt = math.exp(log_beta + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _two_sided_t_pvalue(t_statistic: float, degrees_of_freedom: float) -> float:
    """由 t 统计量与自由度计算双侧 p 值；无穷大 t 对应 p=0。"""
    if not math.isfinite(t_statistic):
        return 0.0
    if degrees_of_freedom <= 0:
        return 1.0
    x = degrees_of_freedom / (degrees_of_freedom + t_statistic * t_statistic)
    p_value = _regularized_beta(x, degrees_of_freedom / 2.0, 0.5)
    return min(1.0, max(0.0, p_value))


def mean_return_t_test(returns: Sequence[float]) -> TTestResult:
    """单样本双侧 t 检验：检验均值是否显著异于 0。

    参数:
        returns: 收益率（或逐笔盈亏）序列。

    返回:
        TTestResult(t_statistic, p_value, n_obs, degrees_of_freedom)，
        可按 (t, p) 解包。样本少于 2 个或样本方差为 0 时不抛异常：
        全零序列返回 t=0、p=1；非零常数序列返回 t=inf、p=0（统计上完全可区分）。

    说明:
        精确 p 值使用 Student-t 分布的正则化不完全贝塔函数计算，
        未使用 scipy；若数值实现异常，上层可退化为正态近似。
    """
    values = _finite_array(returns)
    n_obs = int(values.size)
    if n_obs < 2:
        return TTestResult(0.0, 1.0, n_obs, 0)
    mean = float(values.mean())
    sample_std = float(values.std(ddof=1))
    if sample_std <= 1e-15:
        if abs(mean) <= 1e-15:
            return TTestResult(0.0, 1.0, n_obs, n_obs - 1)
        return TTestResult(math.inf if mean > 0 else -math.inf, 0.0, n_obs, n_obs - 1)
    t_statistic = mean / (sample_std / math.sqrt(n_obs))
    p_value = _two_sided_t_pvalue(t_statistic, n_obs - 1)
    return TTestResult(float(t_statistic), p_value, n_obs, n_obs - 1)


def bootstrap_confidence_interval(
    returns: Sequence[float],
    statistic: Callable[[np.ndarray], float] | None = None,
    n: int = 2000,
    alpha: float = 0.05,
    seed: int = 42,
) -> ConfidenceInterval:
    """非参数百分位 bootstrap 置信区间。

    参数:
        returns: 样本序列。
        statistic: 统计量函数，默认均值（np.mean）。
        n: 重采样次数。
        alpha: 显著性水平，返回 [alpha/2, 1-alpha/2] 分位数区间。
        seed: 随机种子，保证可复现。

    返回:
        ConfidenceInterval(lower, upper)，可按 (lower, upper) 解包；
        空序列返回 (0.0, 0.0)。
    """
    values = _finite_array(returns)
    if values.size == 0:
        return ConfidenceInterval(0.0, 0.0)
    if statistic is None:
        statistic = np.mean
    rng = np.random.default_rng(seed)
    sample_count = max(1, int(n))
    indices = rng.integers(0, values.size, size=(sample_count, values.size))
    resamples = values[indices]
    if statistic is np.mean:
        bootstrap_values = resamples.mean(axis=1)
    else:
        bootstrap_values = np.array(
            [float(statistic(row)) for row in resamples], dtype=float
        )
    alpha = min(1.0, max(0.0, float(alpha)))
    lower = float(np.quantile(bootstrap_values, alpha / 2.0))
    upper = float(np.quantile(bootstrap_values, 1.0 - alpha / 2.0))
    return ConfidenceInterval(lower, upper)


def monte_carlo_permutation_pvalue(
    trade_pnls: Sequence[float],
    n: int = 2000,
    seed: int = 42,
) -> float:
    """符号翻转置换检验：检验平均盈亏是否显著为正（单侧）。

    原假设为盈亏关于 0 对称（均值为 0）。每次随机对全部盈亏乘以 ±1，
    统计量为置换样本均值；p 值为 (1 + 不小于观测均值的置换次数) / (n + 1)。
    空序列或观测均值不大于 0 时直接返回 1.0（无正向显著性证据）。
    """
    values = _finite_array(trade_pnls)
    if values.size == 0:
        return 1.0
    observed_mean = float(values.mean())
    if observed_mean <= 0.0:
        return 1.0
    rng = np.random.default_rng(seed)
    permutation_count = max(1, int(n))
    signs = rng.choice(np.array([-1.0, 1.0]), size=(permutation_count, values.size))
    permutation_means = (signs * values).mean(axis=1)
    exceed = int(np.sum(permutation_means >= observed_mean - 1e-12))
    return float((1 + exceed) / (permutation_count + 1))


def _normal_cdf(z: float) -> float:
    """标准正态累积分布函数（math.erfc 实现）。"""
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def _normal_ppf(p: float) -> float:
    """标准正态分位数（Acklam 有理近似），p 截断在 (0,1) 内。"""
    p = min(1.0 - 1e-12, max(1e-12, float(p)))
    # 系数来自 Peter Acklam 的正态逆函数近似。
    a = [-3.969683028665376e+01, 2.209460984245205e+02,
         -2.759285104469687e+02, 1.383577518672690e+02,
         -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02,
         -1.556989798598866e+02, 6.680131188771972e+01,
         -1.255495511206333e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01,
         -2.400758277161838e+00, -2.549732539343734e+00,
         4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01,
         2.445134137142996e+00, 3.754408661907416e+00]
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
               (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
           ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)


def _return_moments(returns: np.ndarray) -> tuple[float, float, float, float]:
    """返回均值、标准差、偏度、原始四阶矩（非超额峰度）。"""
    n = returns.size
    mean = float(returns.mean())
    std = float(returns.std(ddof=0))
    if std <= 1e-15 or n < 2:
        return mean, std, 0.0, 3.0
    standardized = (returns - mean) / std
    skew = float(np.mean(standardized ** 3))
    raw_kurtosis = float(np.mean(standardized ** 4))
    return mean, std, skew, raw_kurtosis


def probabilistic_sharpe_ratio(returns: Sequence[float], benchmark_sr: float = 0.0) -> float:
    """概率夏普比率 PSR：真实夏普高于基准（默认 0）的概率。

    使用 Bailey & López de Prado 公式，考虑样本长度、偏度与峰度。
    空序列/零方差返回 0.5（无证据，等价于抛硬币）。
    """
    values = _finite_array(returns)
    n = int(values.size)
    if n < 2:
        return 0.5
    mean, std, skew, raw_kurtosis = _return_moments(values)
    if std <= 1e-15:
        # 常数正收益：夏普可视为无穷，PSR 趋近 1；常数零收益为 0.5。
        return 1.0 if mean > 0 else 0.5
    sharpe = mean / std
    denominator_squared = 1.0 - skew * sharpe + (raw_kurtosis - 1.0) / 4.0 * sharpe ** 2
    denominator = math.sqrt(max(1e-15, denominator_squared))
    z = (sharpe - float(benchmark_sr)) * math.sqrt(n - 1) / denominator
    return min(1.0, max(0.0, _normal_cdf(z)))


def _expected_maximum_sharpe(trials: int) -> float:
    """多重试验下期望最大夏普的近似值（Bailey-López de Prado）。

    试验数 <=1 时基准为 0；否则使用极值理论近似：
    (1-γ)Φ^-1(1-1/N) + γΦ^-1(1-1/(N·e))。
    """
    if trials <= 1:
        return 0.0
    z1 = _normal_ppf(1.0 - 1.0 / trials)
    z2 = _normal_ppf(1.0 - 1.0 / (trials * math.e))
    return (1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2


def deflated_sharpe_ratio(returns: Sequence[float], trials: int) -> float:
    """通缩夏普比率 DSR：扣除多重参数试验导致的高估后，夏普仍显著的概率。

    trials 为总试验次数（候选参数 × 策略族等）。试验次数越大，
    期望最大夏普基准越高，DSR 单调不增（同一样本下）。
    """
    trials = max(1, int(trials))
    benchmark_sr = _expected_maximum_sharpe(trials)
    return probabilistic_sharpe_ratio(returns, benchmark_sr=benchmark_sr)


def benjamini_hochberg(pvalues: Sequence[float]) -> list[float]:
    """Benjamini-Hochberg  FDR 校正，返回与输入顺序一致的调整后 p 值。

    空输入返回空列表；调整值截断在 [0, 1]，并按从大到小方向保证单调。
    """
    p_array = np.asarray(list(pvalues), dtype=float)
    m = int(p_array.size)
    if m == 0:
        return []
    p_array = np.clip(p_array, 0.0, 1.0)
    order = np.argsort(p_array, kind="mergesort")
    sorted_p = p_array[order]
    adjusted = sorted_p * m / np.arange(1, m + 1)
    # 从最大 p 向最小 p 做累积最小值，保证 BH 调整值单调。
    running_min = 1.0
    for index in range(m - 1, -1, -1):
        running_min = min(running_min, float(adjusted[index]))
        adjusted[index] = min(1.0, running_min)
    result = np.empty(m, dtype=float)
    result[order] = adjusted
    return [float(value) for value in result]


def evaluate_significance(
    returns: Sequence[float],
    trials: int,
    seed: int = 42,
    alpha: float = DEFAULT_ALPHA,
    bootstrap_n: int = 2000,
    dsr_threshold: float = DEFAULT_DSR_THRESHOLD,
) -> dict:
    """一站式显著性评估。

    参数:
        returns: 开发段逐笔净盈亏，或权益曲线收益率。
        trials: 本次研究的总参数/策略试验次数，用于 DSR 通缩。
        seed: bootstrap 随机种子。
        alpha: t 检验与 bootstrap 使用的显著性水平。
        bootstrap_n: bootstrap 重采样次数。
        dsr_threshold: DSR 显著阈值（默认 0.95）。

    返回字典包含:
        p_value、t_statistic、bootstrap_lower、bootstrap_upper、
        psr、dsr、significant、n_obs、trials、alpha、mean_return、
        permutation_pvalue。

    显著判定（同时满足，属于更严格的新增约束）:
        1) 双侧 t 检验 p < alpha；
        2) bootstrap 95% 置信下界 > 0；
        3) DSR >= dsr_threshold（已扣除多重试验偏差）；
        4) 样本量至少 2。
    """
    values = _finite_array(returns)
    n_obs = int(values.size)
    t_result = mean_return_t_test(values)
    ci = bootstrap_confidence_interval(
        values, n=bootstrap_n, alpha=alpha, seed=seed
    )
    psr = probabilistic_sharpe_ratio(values)
    dsr = deflated_sharpe_ratio(values, trials)
    permutation_p = monte_carlo_permutation_pvalue(values, n=bootstrap_n, seed=seed)
    mean_return = float(values.mean()) if n_obs else 0.0

    significant = (
        n_obs >= 2
        and t_result.p_value < alpha
        and ci.lower > 0.0
        and dsr >= dsr_threshold
    )
    return {
        "p_value": float(t_result.p_value),
        "t_statistic": float(t_result.t_statistic) if math.isfinite(t_result.t_statistic) else None,
        "bootstrap_lower": float(ci.lower),
        "bootstrap_upper": float(ci.upper),
        "psr": float(psr),
        "dsr": float(dsr),
        "permutation_pvalue": float(permutation_p),
        "significant": bool(significant),
        "n_obs": n_obs,
        "trials": max(1, int(trials)),
        "alpha": float(alpha),
        "dsr_threshold": float(dsr_threshold),
        "mean_return": mean_return,
    }


__all__ = [
    "TTestResult",
    "ConfidenceInterval",
    "mean_return_t_test",
    "bootstrap_confidence_interval",
    "monte_carlo_permutation_pvalue",
    "probabilistic_sharpe_ratio",
    "deflated_sharpe_ratio",
    "benjamini_hochberg",
    "evaluate_significance",
]
