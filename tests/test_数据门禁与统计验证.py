# -*- coding: utf-8 -*-
"""工作包 W1 测试：数据质量门禁、统计显著性、绩效指标补齐、运行清单与滚动窗口。

全部使用临时目录构造最小合法行情索引，不读取真实 data/ 目录。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from inv.backtest.metrics import calculate_metrics
from inv.backtest.optimizer import (
    RollingWalkForward,
    WalkForwardOptimizer,
    stitch_oos_equity,
)
from inv.backtest.reporter import BacktestReporter
from inv.backtest.statistics import (
    benjamini_hochberg,
    bootstrap_confidence_interval,
    deflated_sharpe_ratio,
    evaluate_significance,
    mean_return_t_test,
    monte_carlo_permutation_pvalue,
    probabilistic_sharpe_ratio,
)
from inv.domain.models import PerformanceMetrics, Trade
from inv.实验记录 import (
    INDEX_FILENAME,
    append_run_index,
    build_run_manifest,
    manifest_sidecar_name,
    normalize_datasets,
    write_manifest,
)


def _build_history_root(
    tmp_dir: str,
    *,
    quality_status: str = "CURATED",
    quality_flags: str = "",
    symbol: str = "BTC",
    timeframe: str = "D1",
) -> Path:
    """构造与 load_history 查询匹配的最小 sqlite 索引 + parquet 行情。"""
    root = Path(tmp_dir)
    (root / "metadata").mkdir(parents=True, exist_ok=True)
    processed = root / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    parquet_path = processed / "BTC_D1.parquet"

    # 与真实行情一致：timestamp 为 datetime/Timestamp，load_history 会调用 .timestamp()。
    timestamps = pd.date_range("2023-11-14", periods=20, freq="D")
    frame = pd.DataFrame({
        "timestamp": timestamps,
        "open": [100.0 + i * 0.01 for i in range(20)],
        "high": [100.2 + i * 0.01 for i in range(20)],
        "low": [99.8 + i * 0.01 for i in range(20)],
        "close": [100.0 + i * 0.01 for i in range(20)],
        "spread": [0.01] * 20,
        "volume": [100.0] * 20,
        "is_complete": [True] * 20,
        "quality_status": [quality_status] * 20,
        "quality_flags": [quality_flags] * 20,
        "price_basis": ["binance_spot"] * 20,
    })
    frame.to_parquet(parquet_path)
    digest = hashlib.sha256(parquet_path.read_bytes()).hexdigest()

    db_path = root / "metadata" / "history.sqlite3"
    connection = sqlite3.connect(db_path)
    connection.executescript(
        """
        CREATE TABLE dataset_heads (
            symbol TEXT, timeframe TEXT, channel TEXT, version TEXT
        );
        CREATE TABLE dataset_versions (
            version TEXT, artifact_path TEXT
        );
        CREATE TABLE data_aliases (
            logical_path TEXT, object_id TEXT
        );
        CREATE TABLE data_objects (
            object_id TEXT, path TEXT, stored_sha256 TEXT
        );
        """
    )
    artifact = "processed/BTC_D1.parquet"
    connection.execute(
        "INSERT INTO dataset_heads VALUES (?, ?, 'curated', 'v1')",
        (symbol, timeframe),
    )
    connection.execute(
        "INSERT INTO dataset_versions VALUES ('v1', ?)", (artifact,)
    )
    connection.execute(
        "INSERT INTO data_aliases VALUES (?, 'obj1')", (artifact,)
    )
    connection.execute(
        "INSERT INTO data_objects VALUES ('obj1', ?, ?)", (artifact, digest)
    )
    connection.commit()
    connection.close()
    return root


class 数据质量门禁测试(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_legacy_only_默认拒绝且列出资产周期标记(self) -> None:
        from inv.历史行情 import load_history

        root = _build_history_root(self._tmp.name, quality_flags="LEGACY_ONLY")
        with self.assertRaises(ValueError) as raised:
            load_history(root)
        message = str(raised.exception)
        self.assertIn("BTC/D1", message)
        self.assertIn("LEGACY_ONLY", message)

    def test_raw_source_unavailable_默认拒绝(self) -> None:
        from inv.历史行情 import load_history

        root = _build_history_root(
            self._tmp.name, quality_flags="RAW_SOURCE_UNAVAILABLE"
        )
        with self.assertRaises(ValueError) as raised:
            load_history(root)
        self.assertIn("RAW_SOURCE_UNAVAILABLE", str(raised.exception))

    def test_非curated状态默认拒绝(self) -> None:
        from inv.历史行情 import load_history

        root = _build_history_root(
            self._tmp.name, quality_status="PARTIAL"
        )
        with self.assertRaises(ValueError) as raised:
            load_history(root)
        self.assertIn("CURATED", str(raised.exception))

    def test_显式override放行且写入探索元数据(self) -> None:
        from inv.历史行情 import load_history

        root = _build_history_root(self._tmp.name, quality_flags="LEGACY_ONLY")
        history = load_history(root, require_curated=False)
        bars, meta = history[("BTC", "D1")]
        self.assertEqual(len(bars), 20)
        self.assertFalse(meta["curated"])
        self.assertEqual(meta["quality_gate"], "exploratory_override")
        self.assertIn("LEGACY_ONLY", meta["quality_flags"])
        self.assertTrue(meta["quality_blockers"])

    def test_严格通过写入curated元数据(self) -> None:
        from inv.历史行情 import load_history

        root = _build_history_root(self._tmp.name)
        history = load_history(root)
        _bars, meta = history[("BTC", "D1")]
        self.assertTrue(meta["curated"])
        self.assertEqual(meta["quality_gate"], "curated")
        self.assertEqual(meta["quality_blockers"], [])
        self.assertEqual(meta["rows"], 20)

    def test_aligned_history默认严格且可显式放行(self) -> None:
        from 策略研究 import aligned_history

        curated_root = _build_history_root(self._tmp.name)
        aligned = aligned_history(curated_root)
        self.assertIn(("BTC", "D1"), aligned)
        self.assertTrue(aligned[("BTC", "D1")][1]["curated"])

        legacy_dir = tempfile.mkdtemp()
        legacy_root = _build_history_root(legacy_dir, quality_flags="LEGACY_ONLY")
        with self.assertRaises(ValueError):
            aligned_history(legacy_root)
        overridden = aligned_history(legacy_root, require_curated=False)
        self.assertEqual(
            overridden[("BTC", "D1")][1]["quality_gate"],
            "exploratory_override",
        )


class 统计显著性测试(unittest.TestCase):
    def test_t检验已知序列数值合理(self) -> None:
        # 均值 0.15、样本标准差 sqrt(0.005)、n=2，t=3，df=1，双侧 p≈0.2048。
        result = mean_return_t_test([0.1, 0.2])
        self.assertAlmostEqual(result.t_statistic, 3.0, places=6)
        self.assertAlmostEqual(result.p_value, 0.2048, places=3)
        self.assertEqual(result.n_obs, 2)

    def test_t检验空序列与零方差不抛异常(self) -> None:
        empty = mean_return_t_test([])
        self.assertEqual(empty.p_value, 1.0)
        self.assertEqual(empty.n_obs, 0)
        constant = mean_return_t_test([0.0, 0.0, 0.0])
        self.assertEqual(constant.p_value, 1.0)
        positive_constant = mean_return_t_test([0.1, 0.1])
        self.assertEqual(positive_constant.p_value, 0.0)

    def test_bootstrap区间包含均值且可复现(self) -> None:
        rng = np.random.default_rng(42)
        values = list(rng.normal(0.05, 0.1, 300))
        first = bootstrap_confidence_interval(values, n=1000, seed=7)
        second = bootstrap_confidence_interval(values, n=1000, seed=7)
        self.assertEqual(first, second)
        mean = float(np.mean(values))
        self.assertLessEqual(first.lower, mean)
        self.assertGreaterEqual(first.upper, mean)
        self.assertLess(first.lower, first.upper)

    def test_置换检验显著与不显著(self) -> None:
        rng = np.random.default_rng(1)
        positive = list(rng.normal(0.08, 0.1, 200))
        p_value = monte_carlo_permutation_pvalue(positive, n=1000, seed=3)
        self.assertLess(p_value, 0.05)
        self.assertEqual(monte_carlo_permutation_pvalue([0.0, 0.0, 0.0]), 1.0)
        self.assertEqual(monte_carlo_permutation_pvalue([]), 1.0)

    def test_BH校正保持顺序且单调(self) -> None:
        raw = [0.001, 0.01, 0.03, 0.5]
        adjusted = benjamini_hochberg(raw)
        self.assertEqual(len(adjusted), 4)
        self.assertAlmostEqual(adjusted[0], 0.004, places=6)
        self.assertAlmostEqual(adjusted[1], 0.02, places=6)
        self.assertAlmostEqual(adjusted[2], 0.04, places=6)
        self.assertAlmostEqual(adjusted[3], 0.5, places=6)
        self.assertTrue(all(0.0 <= value <= 1.0 for value in adjusted))
        self.assertEqual(benjamini_hochberg([]), [])
        # 原始顺序映射：乱序输入也应回到原位置。
        shuffled = benjamini_hochberg([0.5, 0.001, 0.03, 0.01])
        self.assertAlmostEqual(shuffled[1], 0.004, places=6)

    def test_DSR随试验次数增大不增(self) -> None:
        rng = np.random.default_rng(5)
        values = list(rng.normal(0.05, 0.1, 300))
        dsr_small = deflated_sharpe_ratio(values, trials=4)
        dsr_large = deflated_sharpe_ratio(values, trials=1000)
        self.assertGreaterEqual(dsr_small, dsr_large)
        # DSR 不应高于未扣减试验偏差的 PSR。
        self.assertLessEqual(dsr_small, probabilistic_sharpe_ratio(values) + 1e-12)

    def test_evaluate显著真假案例与边界(self) -> None:
        rng = np.random.default_rng(42)
        strong = list(rng.normal(0.06, 0.1, 250))
        strong_result = evaluate_significance(strong, trials=12, seed=42)
        for key in (
            "p_value", "bootstrap_lower", "bootstrap_upper", "psr", "dsr",
            "significant", "n_obs", "trials",
        ):
            self.assertIn(key, strong_result)
        self.assertTrue(strong_result["significant"])
        self.assertGreater(strong_result["bootstrap_lower"], 0.0)
        self.assertEqual(strong_result["trials"], 12)
        self.assertEqual(strong_result["n_obs"], 250)

        noise = list(rng.normal(0.0, 0.1, 250))
        noise_result = evaluate_significance(noise, trials=12, seed=42)
        self.assertFalse(noise_result["significant"])

        empty_result = evaluate_significance([], trials=10)
        self.assertFalse(empty_result["significant"])
        self.assertEqual(empty_result["n_obs"], 0)
        self.assertEqual(empty_result["p_value"], 1.0)


class 绩效指标补齐测试(unittest.TestCase):
    def test_PerformanceMetrics新字段有默认值(self) -> None:
        metrics = PerformanceMetrics(
            net_profit=0.0, volatility=0.0, max_drawdown=0.0,
            sharpe_ratio=0.0, sortino_ratio=0.0, win_rate=0.0,
            payoff_ratio=0.0, profit_factor=0.0, risk_reward_ratio=0.0,
            trade_count=0, turnover=0.0, cost_ratio=0.0, cvar=0.0,
        )
        self.assertEqual(metrics.max_drawdown_duration, 0)
        self.assertEqual(metrics.max_consecutive_losses, 0)
        self.assertEqual(metrics.var_95, 0.0)
        self.assertEqual(metrics.skewness, 0.0)
        self.assertEqual(metrics.kurtosis, 0.0)

    def test_指标计算连亏回撤时长VaR偏度峰度(self) -> None:
        equity = [100.0, 100.0, 90.0, 90.0, 100.0]
        trades = [
            Trade(0, 1, "long", 1, 100, 99, -1.0, 0.0),
            Trade(1, 2, "long", 1, 99, 98, -1.0, 0.0),
            Trade(2, 3, "long", 1, 98, 100, 2.0, 0.0),
        ]
        metrics = calculate_metrics(equity, trades)
        self.assertEqual(metrics.max_consecutive_losses, 2)
        self.assertEqual(metrics.max_drawdown_duration, 2)
        self.assertGreaterEqual(metrics.var_95, 0.0)
        self.assertTrue(np.isfinite(metrics.skewness))
        self.assertTrue(np.isfinite(metrics.kurtosis))

    def test_报告持仓时长单位换算与连亏展示(self) -> None:
        trades = [
            Trade(0.0, 3600.0, "long", 1, 100, 101, 1.0, 0.1),
            Trade(3600.0, 7200.0, "long", 1, 101, 100, -1.0, 0.1),
            Trade(7200.0, 10800.0, "long", 1, 100, 99, -1.0, 0.1),
        ]
        stats = BacktestReporter._trade_stats(trades)
        self.assertIn("平均持仓时长", stats)
        self.assertIn("小时", stats)
        self.assertNotIn("个周期", stats)
        self.assertIn("最大连续亏损", stats)
        self.assertIn("2 笔", stats)

        # 不足 1 小时按秒展示。
        short_stats = BacktestReporter._trade_stats([
            Trade(0.0, 10.0, "long", 1, 100, 101, 1.0, 0.1)
        ])
        self.assertIn("秒", short_stats)

        metrics = calculate_metrics([100, 99, 100], trades)
        report = BacktestReporter.text_report(
            type("Result", (), {
                "metrics": metrics, "trades": tuple(trades), "diagnostics": {},
            })(),
            "单元测试策略",
        )
        self.assertIn("最长回撤持续周期", report)
        self.assertIn("最大连续亏损笔数", report)


class 运行清单测试(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_清单字段完整(self) -> None:
        manifest = build_run_manifest(
            "development",
            params={"candidates": 4},
            data_datasets={
                "BTC/D1": {
                    "sha256": "abc123", "version": "v1", "rows": 100,
                    "quality_status": ["CURATED"], "quality_flags": [],
                    "curated": True, "quality_gate": "curated",
                }
            },
            seed=42,
            implementation_hash="deadbeef",
            extra={"source_override": False},
        )
        self.assertRegex(
            manifest["run_id"], r"^\d{8}T\d{6}Z-[0-9a-f]{8}$"
        )
        self.assertTrue(manifest["created_at"].endswith("+00:00"))
        self.assertTrue(manifest["python_version"])
        self.assertTrue(manifest["platform"])
        self.assertTrue(
            manifest["git_commit"] == "未记录"
            or re.fullmatch(r"[0-9a-f]{40}", manifest["git_commit"])
        )
        self.assertEqual(manifest["implementation_hash"], "deadbeef")
        self.assertEqual(manifest["seed"], 42)
        self.assertEqual(manifest["params"]["candidates"], 4)
        dataset = manifest["datasets"]["BTC/D1"]
        self.assertEqual(dataset["sha256"], "abc123")
        self.assertEqual(dataset["version"], "v1")
        self.assertEqual(dataset["rows"], 100)
        self.assertEqual(dataset["quality_gate"], "curated")
        self.assertEqual(manifest["extra"]["source_override"], False)

    def test_数据集归一化容忍缺失与路径(self) -> None:
        normalized = normalize_datasets({
            "BTC/D1": {"rows": 10},
            "ETH/H4": "not_exist.parquet",
        })
        self.assertEqual(normalized["BTC/D1"]["sha256"], "未记录")
        self.assertEqual(normalized["BTC/D1"]["quality_status"], [])
        self.assertEqual(normalized["ETH/H4"]["sha256"], "未记录")

    def test_原子写入与JSONL追加(self) -> None:
        first = build_run_manifest("development", seed=1)
        second = build_run_manifest("finalize", seed=2)
        path = write_manifest(self.directory, "开发研究.manifest.json", first)
        self.assertTrue(path.exists())
        loaded = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["run_id"], first["run_id"])

        index_path = append_run_index(self.directory, first)
        append_run_index(self.directory, second)
        self.assertEqual(index_path.name, INDEX_FILENAME)
        lines = index_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["run_id"], first["run_id"])
        self.assertEqual(json.loads(lines[1])["run_id"], second["run_id"])
        self.assertNotEqual(first["run_id"], second["run_id"])

    def test_清单侧车文件名(self) -> None:
        self.assertEqual(
            manifest_sidecar_name("开发研究.json"), "开发研究.manifest.json"
        )
        self.assertEqual(
            manifest_sidecar_name("开发研究"), "开发研究.manifest.json"
        )


class RollingWalkForward测试(unittest.TestCase):
    def test_固定长度滚动窗与扩张窗区别(self) -> None:
        rolling = RollingWalkForward(
            optimizer=object(), window_size=40, test_size=10, step_size=10
        )
        windows = rolling.windows(100)
        self.assertTrue(windows)
        # 第二个窗口训练起点应前移，而不是始终为 0。
        self.assertGreater(windows[1].train_start, windows[0].train_start)
        for window in windows:
            self.assertEqual(
                window.train_end - window.train_start,
                min(40, window.test_start),
            )

        expanding = WalkForwardOptimizer(
            optimizer=object(), window_size=40, test_size=10, step_size=10,
            expanding=True,
        )
        expanding_windows = expanding.windows(100)
        self.assertEqual(expanding_windows[1].train_start, 0)
        self.assertEqual(expanding_windows[0].train_start, 0)

    def test_拼接OOS权益曲线连续且去重点(self) -> None:
        segments = [[100.0, 101.0], [101.0, 102.0], [102.0, 103.0]]
        stitched = stitch_oos_equity(segments)
        self.assertEqual(stitched, [100.0, 101.0, 102.0, 103.0])

        scaled = stitch_oos_equity(
            [[100.0, 101.0], [101.0, 102.0]], initial_equity=5000.0
        )
        self.assertAlmostEqual(scaled[0], 5000.0)
        self.assertAlmostEqual(scaled[-1], 5100.0)
        self.assertEqual(stitch_oos_equity([]), [])

    def test_运行后记录有序OOS曲线(self) -> None:
        from inv.backtest.engine import BacktestEngine
        from inv.backtest.optimizer import ParameterOptimizer, ParameterGrid
        from inv.domain.settings import StrategySettings
        from inv.strategy.momentum import MomentumStrategy

        bars = [
            type("Bar", (), {
                "timestamp": float(i), "open": 100 + i * 0.01,
                "high": 100.2 + i * 0.01, "low": 99.8 + i * 0.01,
                "close": 100.0 + i * 0.01, "spread": 0.01, "volume": 100.0,
            })()
            for i in range(120)
        ]
        engine = BacktestEngine()
        optimizer = ParameterOptimizer(
            engine,
            lambda params: MomentumStrategy("m", "TEST"),
            ParameterGrid({}),
        )
        wf = RollingWalkForward(
            optimizer, window_size=40, test_size=10, step_size=10
        )
        settings = StrategySettings(symbol="TEST", magic=7)
        wf.run(bars, method="grid")
        self.assertTrue(wf.oos_curves)
        stitched = stitch_oos_equity(wf.oos_curves)
        self.assertTrue(stitched)
        # 拼接长度等于各分段长度之和减去重复的相邻首点。
        expected_length = sum(len(curve) for curve in wf.oos_curves) - (len(wf.oos_curves) - 1)
        self.assertEqual(len(stitched), expected_length)
        self.assertTrue(all(np.isfinite(value) for value in stitched))
        self.assertAlmostEqual(stitched[0], wf.oos_curves[0][0])


if __name__ == "__main__":
    unittest.main()
