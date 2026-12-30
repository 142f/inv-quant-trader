"""外部宏观/衍生品因子加载与严格因果对齐（W2-P0-1）。

设计约定：
- 不读取项目禁读的数据目录；因子文件路径由调用方显式传入（如测试中的 tmp_path）。
- 路径不存在时 ``load_factor_table`` 返回空 dict，不抛异常、不联网。
- 对齐只允许使用 ``<= 当前已闭合 K 线时间戳`` 的最近一条因子，禁止未来函数；
  因子缺失时数值列为 NaN，并由 ``factor_available`` 标记（策略层可按中性 0 处理）。
- 因子表统一结构：``{epoch_seconds: {因子列名: float}}``，时间戳升序。
"""

from __future__ import annotations

import bisect
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd


# 品种对应的外部因子 schema（仅用于文档、缺列补齐与覆盖率统计）。
FACTOR_SCHEMA: dict[str, tuple[str, ...]] = {
    "XAU": (
        "dxy_return",        # 美元指数收益率
        "us10y_change",      # 美债 10Y 收益率变动
        "real_yield_change",  # 实际利率变动
        "etf_flow",          # 黄金 ETF 资金流
        "event_risk",        # 事件风险打分（如避险/议息）
    ),
    "BTC": (
        "funding_rate",          # 永续资金费率
        "basis",                 # 期现基差
        "open_interest_change",  # 持仓量变化
        "long_short_ratio",      # 多空持仓比
    ),
}

# 全部已知因子列（跨品种去重，保持声明顺序）。
ALL_FACTOR_COLUMNS: tuple[str, ...] = tuple(
    dict.fromkeys(col for cols in FACTOR_SCHEMA.values() for col in cols)
)

# 时间戳列的常见命名（按优先级匹配）。
_TIME_COLUMNS = (
    "timestamp", "time", "date", "datetime", "ts",
    "open_time", "close_time", "trade_time",
)


def schema_for(asset: str | None = None) -> tuple[str, ...]:
    """返回指定品种的因子列；asset 为 None 时返回全部已知列。"""
    if asset is None:
        return ALL_FACTOR_COLUMNS
    key = str(asset).upper()
    return FACTOR_SCHEMA.get(key, ALL_FACTOR_COLUMNS)


def _to_epoch(value: Any) -> float | None:
    """把多种时间表示统一为 UTC 秒级时间戳；无法解析时返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float, np.integer, np.floating)):
        v = float(value)
        if not math.isfinite(v):
            return None
        # 毫秒级时间戳（约 1e11 以上）换算为秒。
        if v > 1e11:
            v /= 1000.0
        return v
    try:
        ts = pd.to_datetime(value, errors="coerce")
    except (ValueError, TypeError):
        return None
    if pd.isna(ts):
        return None
    if isinstance(ts, pd.Timestamp):
        if ts.tzinfo is None:
            # 裸时间字符串按 UTC 处理，避免本机时区造成对齐偏移。
            ts = ts.tz_localize("UTC")
        return ts.timestamp()
    return float(pd.Timestamp(ts).timestamp())


def _detect_time_column(df: pd.DataFrame) -> str | None:
    for col in _TIME_COLUMNS:
        if col in df.columns:
            return col
    # 兜底：首列若可解析为时间也使用它。
    if len(df.columns) > 0:
        first = df.columns[0]
        if _to_epoch(df[first].iloc[0]) is not None:
            return str(first)
    return None


def _frame_to_table(df: pd.DataFrame) -> dict[float, dict[str, float]]:
    """把 DataFrame 转为 ``{epoch: {列: 值}}``；无法解析时间的行被跳过。"""
    time_col = _detect_time_column(df)
    if time_col is None:
        return {}
    table: dict[float, dict[str, float]] = {}
    for _, row in df.iterrows():
        ts = _to_epoch(row[time_col])
        if ts is None:
            continue
        record: dict[str, float] = {}
        for col in df.columns:
            if col == time_col:
                continue
            value = row[col]
            if value is None or (isinstance(value, float) and math.isnan(value)) or pd.isna(value):
                record[str(col)] = np.nan
            else:
                try:
                    record[str(col)] = float(value)
                except (TypeError, ValueError):
                    # 非数值列（如事件标签）保留为原始对象，不参与数值计算。
                    record[str(col)] = value  # type: ignore[assignment]
        # 同一时间戳重复时后值覆盖前值（调用方应保证因子表唯一）。
        table[ts] = record
    return table


def load_factor_table(path: str | Path) -> dict[float, dict[str, Any]]:
    """读取 CSV/Parquet 外部因子文件。

    文件不存在、路径为空或读取结果为空时返回 ``{}``，不抛出异常。
    其余格式错误（如损坏的 Parquet）按原异常向上抛出，便于调用方发现数据问题。
    """
    if path is None or str(path).strip() == "":
        return {}
    p = Path(path)
    if not p.exists() or not p.is_file():
        return {}
    suffix = p.suffix.lower()
    if suffix == ".parquet":
        df = pd.read_parquet(p)
    else:
        # 默认按 CSV 读取；编码失败时尝试 utf-8-sig（带 BOM 的导出文件）。
        try:
            df = pd.read_csv(p)
        except UnicodeDecodeError:
            df = pd.read_csv(p, encoding="utf-8-sig")
    if df is None or len(df) == 0:
        return {}
    return _frame_to_table(df)


def normalize_factor_table(factors: Any) -> dict[float, dict[str, Any]]:
    """把路径、DataFrame、字典等多种输入统一为时间戳索引表。

    支持：
    - ``str/Path``：调用 :func:`load_factor_table`；
    - ``pd.DataFrame``：直接转换；
    - ``dict``：
      - 键为时间戳、值为因子 dict（标准形态）；
      - 或 ``{因子列名: {时间戳: 值}}`` 的列向形态（自动转置）。
    """
    if factors is None:
        return {}
    if isinstance(factors, (str, Path)):
        return load_factor_table(factors)
    if isinstance(factors, pd.DataFrame):
        return _frame_to_table(factors)
    if isinstance(factors, Mapping):
        outer_keys = list(factors.keys())
        outer_is_time = bool(outer_keys) and all(
            _to_epoch(k) is not None for k in outer_keys
        )
        # 行向形态：{时间戳: {因子列: 值}}。外层键可解析为时间戳。
        if outer_is_time:
            table: dict[float, dict[str, Any]] = {}
            for ts_raw, row in factors.items():
                ts = _to_epoch(ts_raw)
                if ts is None:
                    continue
                if isinstance(row, Mapping):
                    table[ts] = {str(k): v for k, v in row.items()}
                else:
                    # 单个标量因子：统一放到 value 列。
                    table[ts] = {"value": row}
            return table
        # 列向形态：{因子列: {时间戳: 值}}；外层键是因子名（非时间），值为时间序列映射。
        first_value = next(iter(factors.values()), None)
        if isinstance(first_value, Mapping):
            transposed: dict[float, dict[str, Any]] = {}
            for col, series in factors.items():
                if not isinstance(series, Mapping):
                    continue
                for ts_raw, value in series.items():
                    ts = _to_epoch(ts_raw)
                    if ts is None:
                        continue
                    transposed.setdefault(ts, {})[str(col)] = value
            return transposed
        # 其余情况按 {时间戳: 标量} 处理。
        scalar_table: dict[float, dict[str, Any]] = {}
        for ts_raw, value in factors.items():
            ts = _to_epoch(ts_raw)
            if ts is None:
                continue
            scalar_table[ts] = {"value": value}
        return scalar_table
    return {}


def _bar_timestamp(bar: Any) -> float | None:
    ts = getattr(bar, "timestamp", None)
    if ts is None:
        return None
    return _to_epoch(ts)


def _is_missing(value: Any) -> bool:
    """空字符串、None、NaN 均视为缺失（pandas 空单元格可能是空串）。"""
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        pass
    return False


def factor_columns(factors: Mapping[float, Mapping[str, Any]]) -> list[str]:
    """收集因子表中出现过的全部数值/标签列（保持首次出现顺序）。"""
    columns: list[str] = []
    for row in factors.values():
        for col in row.keys():
            if col not in columns:
                columns.append(str(col))
    return columns


def attach_factors(
    bars: Sequence[Any],
    factors: Any,
    columns: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """按时间戳严格向后对齐因子到每根 K 线。

    对第 ``i`` 根 K 线，只使用时间戳 ``<= bar_i.timestamp`` 的最近一条因子；
    早于首个因子时间戳的 K 线，因子列为 NaN 且 ``factor_available=0``。

    返回与 ``bars`` 等长的 dict 列表，每项含：
    - 各因子列（缺失为 NaN）；
    - ``factor_available``：该根 K 线是否对齐到可用因子（1/0）。
    """
    table = normalize_factor_table(factors)
    keys = sorted(table.keys())
    if columns is None:
        columns = factor_columns(table)
    columns = [str(c) for c in columns]

    aligned: list[dict[str, Any]] = []
    for bar in bars:
        ts = _bar_timestamp(bar)
        record: dict[str, Any] = {col: np.nan for col in columns}
        record["factor_available"] = 0
        if ts is None or not keys:
            aligned.append(record)
            continue
        idx = bisect.bisect_right(keys, ts) - 1
        if idx < 0:
            aligned.append(record)
            continue
        source = table[keys[idx]]
        for col in columns:
            if col in source and not _is_missing(source[col]):
                record[col] = source[col]
            else:
                record[col] = np.nan
        record["factor_available"] = 1
        aligned.append(record)
    return aligned


def factor_coverage(
    bars: Sequence[Any],
    factors: Any,
    columns: Sequence[str] | None = None,
) -> dict[str, Any]:
    """汇报因子覆盖率：整体可用比例、各列非空比例与缺失列。"""
    aligned = attach_factors(bars, factors, columns=columns)
    total = len(aligned)
    if total == 0:
        return {
            "bars": 0,
            "covered_bars": 0,
            "available_ratio": 0.0,
            "columns": {},
            "missing_columns": [],
        }
    cols = [c for c in aligned[0].keys() if c != "factor_available"]
    col_stats: dict[str, float] = {}
    missing: list[str] = []
    for col in cols:
        finite = sum(
            1 for row in aligned
            if not _is_missing(row.get(col))
        )
        ratio = finite / total
        col_stats[col] = ratio
        if ratio <= 0.0:
            missing.append(col)
    covered = sum(1 for row in aligned if row.get("factor_available") == 1)
    return {
        "bars": total,
        "covered_bars": covered,
        "available_ratio": covered / total,
        "columns": col_stats,
        "missing_columns": missing,
    }


def latest_factor(bars: Sequence[Any], index: int, factors: Any) -> dict[str, Any]:
    """返回指定 K 线位置对齐到的因子行（便捷封装，供策略逐根查询）。"""
    if index < 0 or index >= len(bars):
        return {}
    aligned = attach_factors([bars[index]], factors)
    return aligned[0] if aligned else {}


__all__ = [
    "FACTOR_SCHEMA",
    "ALL_FACTOR_COLUMNS",
    "schema_for",
    "load_factor_table",
    "normalize_factor_table",
    "attach_factors",
    "factor_coverage",
    "factor_columns",
    "latest_factor",
]
