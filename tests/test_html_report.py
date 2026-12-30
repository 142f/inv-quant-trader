"""inv/pipeline/html_report.py 与 ReportGenerationStage HTML 输出的离线回归测试。"""

from __future__ import annotations

import math
from types import SimpleNamespace

from inv.pipeline.base import StageInput
from inv.pipeline.html_report import render_pipeline_html_report
from inv.pipeline.stages import ReportGenerationStage


def _make_metrics(**overrides):
    """构造轻量回测绩效对象。"""
    defaults = {
        "net_profit": 981.63,
        "sharpe_ratio": 1.12,
        "max_drawdown": 0.0256,
        "win_rate": 0.4014,
        "trade_count": 563,
        "calmar_ratio": 1.02,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _make_trade(side="BUY", entry_price=100.0, exit_price=105.0, net_pnl=50.0):
    """构造轻量交易记录对象。"""
    return SimpleNamespace(
        side=side,
        entry_price=entry_price,
        exit_price=exit_price,
        net_pnl=net_pnl,
    )


def _make_result(
    *,
    metrics=None,
    equity_curve=None,
    trades=None,
    diagnostics=None,
):
    """构造轻量 BacktestResult 替代对象，避免依赖外部行情。"""
    return SimpleNamespace(
        metrics=_make_metrics() if metrics is None else metrics,
        equity_curve=[5000.0, 5025.0, 4980.0, 5120.0, 5981.63]
        if equity_curve is None
        else equity_curve,
        trades=[
            _make_trade("BUY", 100.0, 108.5, 85.0),
            _make_trade("SELL", 108.5, 110.0, -15.0),
        ]
        if trades is None
        else trades,
        diagnostics={} if diagnostics is None else diagnostics,
    )


def test_render_normal_report_contains_kpis_charts_scores_and_trades():
    """正常回测结果应渲染 KPI、净值与回撤 SVG、五维评分、交易明细与文本摘要。"""
    evaluation = {
        "correctness": 7.24,
        "profitability": 6.50,
        "drawdown_control": 8.40,
        "stability": 5.10,
        "robustness": 6.90,
        "overall": 6.86,
    }
    html_out = render_pipeline_html_report(
        _make_result(),
        strategy_name="自适应突破",
        symbol="ETH",
        evaluation=evaluation,
        report_text="回测摘要：开发段表现正常",
    )

    assert "<!DOCTYPE html>" in html_out
    assert "自适应突破" in html_out
    assert "ETH" in html_out
    assert "981.63" in html_out
    assert "1.12" in html_out
    assert "2.56%" in html_out
    assert "40.1%" in html_out
    assert "563" in html_out
    assert "1.02" in html_out

    # 内联 SVG 图表与主题/打印变量
    assert 'aria-label="策略净值曲线"' in html_out
    assert 'aria-label="策略水下回撤图"' in html_out
    assert "stroke:var(--line)" in html_out
    assert "@media print" in html_out

    # 五维评分与交易明细
    assert "多维绩效评分（0–10）" in html_out
    assert "综合评分" in html_out
    assert "最近交易明细（共 2 笔，展示末 2 笔）" in html_out
    assert "85.00" in html_out
    assert "-15.00" in html_out
    assert "回测摘要：开发段表现正常" in html_out


def test_render_none_result_fallback():
    """result 为 None 时应返回安全、可读的空结果兜底页面。"""
    html_out = render_pipeline_html_report(
        None,
        strategy_name="空策略",
        symbol="XAU",
    )

    assert "<!DOCTYPE html>" in html_out
    assert "空策略" in html_out
    assert "XAU" in html_out
    assert "无可用回测结果" in html_out
    assert 'aria-label="策略净值曲线"' not in html_out


def test_render_handles_empty_curve_single_point_and_non_finite_metrics():
    """空/单点净值序列以及 NaN/Inf/None 指标均不应抛异常。"""
    result = _make_result(
        metrics=_make_metrics(
            net_profit=float("nan"),
            sharpe_ratio=float("inf"),
            max_drawdown=None,
            win_rate=float("-inf"),
            trade_count=0,
            calmar_ratio=None,
        ),
        equity_curve=[5000.0],
        trades=[],
    )
    html_out = render_pipeline_html_report(result, strategy_name="边界测试", symbol="BTC")

    assert "暂无足够净值采样点，无法绘制曲线。" in html_out
    assert 'aria-label="策略水下回撤图"' not in html_out
    assert "最近交易明细" not in html_out
    assert "—" in html_out
    assert math.isfinite(0.0)


def test_render_escapes_html_in_all_user_controlled_fields():
    """策略名、品种、交易方向与文本报告中的 HTML/JS 字符必须被转义。"""
    xss = '<script>alert("xss")</script>&\'<b>'
    result = _make_result(
        trades=[_make_trade(side=xss, entry_price=1.0, exit_price=2.0, net_pnl=10.0)]
    )
    html_out = render_pipeline_html_report(
        result,
        strategy_name=xss,
        symbol=xss,
        report_text=xss,
    )

    assert "<script>" not in html_out
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_out
    assert "&amp;&#x27;&lt;b&gt;" in html_out


def test_render_truncates_trade_table_to_last_20_and_downsamples_long_curve():
    """交易超过 20 笔时仅展示末 20 笔；长净值曲线可正常降采样绘制。"""
    trades = [_make_trade("BUY", 100.0, 101.0, float(i)) for i in range(1, 31)]
    curve = [5000.0 + i * 1.5 for i in range(400)]
    html_out = render_pipeline_html_report(
        _make_result(equity_curve=curve, trades=trades),
        strategy_name="长序列策略",
        symbol="BTC",
    )

    assert "最近交易明细（共 30 笔，展示末 20 笔）" in html_out
    assert "<td class='num'>11</td>" in html_out
    assert "<td class='num'>30</td>" in html_out
    assert "<td class='num'>10</td>" not in html_out
    assert 'aria-label="策略净值曲线"' in html_out


def test_report_generation_stage_populates_report_html(monkeypatch):
    """ReportGenerationStage.execute() 应返回非空 report_html 与对应长度诊断信息。"""
    from inv.pipeline import stages as stages_mod

    monkeypatch.setattr(
        stages_mod.BacktestReporter,
        "text_report",
        staticmethod(lambda result, name, detailed=True: f"MOCK REPORT {name}"),
    )

    stage = ReportGenerationStage(strategy_name="趋势 <验证>")
    stage_input = StageInput(
        symbol="ETH",
        bars=(),
        config={},
        start_time=0,
        end_time=100,
        previous_output={
            "data": {"backtest_result": _make_result()},
            "metrics": {"overall": 7.5, "correctness": 8.0},
        },
    )

    output = stage.execute(stage_input)
    report_html = output.data["report_html"]

    assert output.data["report_text"] == "MOCK REPORT 趋势 <验证>"
    assert isinstance(report_html, str) and len(report_html) > 200
    assert "<!DOCTYPE html>" in report_html
    assert "趋势 &lt;验证&gt;" in report_html
    assert output.diagnostics["report_html_length"] == len(report_html)
    assert output.diagnostics["report_length"] == len(output.data["report_text"])


def test_report_generation_stage_none_result_fallback():
    """ReportGenerationStage 收到空回测结果时也应生成有效的兜底 HTML 报告。"""
    stage = ReportGenerationStage(strategy_name="空阶段")
    stage_input = StageInput(
        symbol="XAU",
        bars=(),
        config={},
        start_time=0,
        end_time=100,
        previous_output={"data": {}, "metrics": {}},
    )

    output = stage.execute(stage_input)
    report_html = output.data["report_html"]

    assert output.data["report_text"] == "无回测结果，无法生成报告。"
    assert "无可用回测结果" in report_html
    assert output.diagnostics["report_html_length"] == len(report_html)
