"""零外部依赖的量化回测 HTML 报告生成器。

为 Pipeline 的 ``ReportGenerationStage`` 提供自包含 HTML 输出（内联 CSS 与 SVG），
不依赖任何外部 CDN、字体或 JavaScript 框架；不位于 ``implementation_hash()`` 冻结清单内。
"""

from __future__ import annotations

import html
import math
from datetime import datetime, timezone
from typing import Any, Sequence


def _esc(value: Any) -> str:
    """转义文本，防止 HTML / XSS 注入。"""
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_num(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return "—"
    try:
        return f"{float(value):,.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return _esc(value)


def _fmt_pct(value: Any, digits: int = 2) -> str:
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return "—"
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


# 可复现元数据字段：(metadata 键, 中文标签, 展示截断长度)。
# 数据版本与数据哈希接受多个常见别名，便于不同流水线阶段传入。
_METADATA_FIELDS: tuple[tuple[str, str, int | None], ...] = (
    ("run_id", "运行 ID", None),
    ("implementation_hash", "实现哈希", 12),
    ("seed", "随机种子", None),
    ("data_version", "数据版本", None),
    ("dataset_version", "数据集版本", None),
    ("data_hash", "数据哈希", None),
    ("data_version_hash", "数据版本/哈希", None),
    ("git_commit", "Git 提交", None),
)


def _metadata_generated_at(metadata: Any, fallback: str) -> str:
    """优先使用元数据中的生成时间，否则使用当前 UTC 时间。"""
    if isinstance(metadata, dict):
        value = metadata.get("generated_at")
        if value is not None and str(value).strip():
            return str(value)
    return fallback


def _build_metadata_html(metadata: Any) -> str:
    """把 run_metadata 渲染为转义后的可复现键值行；无有效字段时返回空串。

    所有值（含 run_id、哈希、commit）均经过 ``_esc`` 转义，防止元数据中的
    HTML/脚本字符注入报告。实现哈希只展示前 12 位。
    """
    if not isinstance(metadata, dict) or not metadata:
        return ""
    parts: list[str] = []
    for key, label, max_len in _METADATA_FIELDS:
        value = metadata.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        text = str(value)
        if max_len is not None and len(text) > max_len:
            text = text[:max_len]
        parts.append(
            f'<span class="meta-kv"><span class="meta-k">{_esc(label)}</span>'
            f'<span class="meta-v">{_esc(text)}</span></span>'
        )
    if not parts:
        return ""
    return (
        '<div class="run-meta"><span class="meta-title">可复现元数据</span>'
        + '<span class="meta-sep">·</span>'.join(parts)
        + "</div>"
    )


def _extract_curve_values(equity_curve: Sequence[Any]) -> list[float]:
    """从净值序列中提取浮点数列表（兼容 float、dict 或含 equity 属性的对象）。"""
    values: list[float] = []
    for item in equity_curve or ():
        raw: Any = item
        if isinstance(item, dict):
            raw = item.get("equity", item.get("value"))
        elif hasattr(item, "equity"):
            raw = getattr(item, "equity")
        try:
            num = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num):
            values.append(num)
    return values


def _build_svg_curve(values: list[float], *, width: int = 760, height: int = 200) -> str:
    """生成内联 SVG 净值折线图（含面积填充与起止标注）。"""
    if len(values) < 2:
        return (
            '<div class="empty-chart">暂无足够净值采样点，无法绘制曲线。</div>'
        )
    pad_x, pad_y = 48, 18
    plot_w = width - pad_x * 2
    plot_h = height - pad_y * 2
    v_min, v_max = min(values), max(values)
    span = (v_max - v_min) if v_max > v_min else 1.0

    # 简单等步长降采样，控制 HTML 体积
    max_points = 180
    if len(values) > max_points:
        step = (len(values) - 1) / (max_points - 1)
        sampled = [values[round(i * step)] for i in range(max_points)]
    else:
        sampled = values

    def _x(idx: int) -> float:
        return pad_x + (idx / (len(sampled) - 1)) * plot_w

    def _y(val: float) -> float:
        return pad_y + plot_h - ((val - v_min) / span) * plot_h

    points = [f"{_x(i):.1f},{_y(v):.1f}" for i, v in enumerate(sampled)]
    polyline = " ".join(points)
    area = f"{pad_x:.1f},{pad_y + plot_h:.1f} " + polyline + f" {pad_x + plot_w:.1f},{pad_y + plot_h:.1f}"
    color = "#10b981" if values[-1] >= values[0] else "#ef4444"
    fill_color = "rgba(16,185,129,0.14)" if values[-1] >= values[0] else "rgba(239,68,68,0.14)"

    return (
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="策略净值曲线">'
        f'<line x1="{pad_x}" y1="{pad_y}" x2="{width - pad_x}" y2="{pad_y}" class="grid-line"/>'
        f'<line x1="{pad_x}" y1="{pad_y + plot_h / 2:.1f}" x2="{width - pad_x}" y2="{pad_y + plot_h / 2:.1f}" class="grid-line"/>'
        f'<line x1="{pad_x}" y1="{pad_y + plot_h}" x2="{width - pad_x}" y2="{pad_y + plot_h}" class="grid-line"/>'
        f'<polygon points="{area}" fill="{fill_color}"/>'
        f'<polyline points="{polyline}" fill="none" stroke="{color}" stroke-width="2.2" stroke-linejoin="round"/>'
        f'<text x="{pad_x - 6}" y="{pad_y + 4}" text-anchor="end" class="axis-label">{v_max:,.0f}</text>'
        f'<text x="{pad_x - 6}" y="{pad_y + plot_h + 4}" text-anchor="end" class="axis-label">{v_min:,.0f}</text>'
        f'<text x="{pad_x}" y="{height - 2}" text-anchor="start" class="axis-label">起点 {values[0]:,.2f}</text>'
        f'<text x="{width - pad_x}" y="{height - 2}" text-anchor="end" class="axis-label">终点 {values[-1]:,.2f}</text>'
        "</svg>"
    )


def _compute_drawdown(values: list[float]) -> list[float]:
    """根据净值序列计算逐点回撤比例（0 或正数）。"""
    peak = -math.inf
    dd: list[float] = []
    for v in values:
        if v > peak:
            peak = v
        dd.append(0.0 if peak <= 0 else (peak - v) / peak)
    return dd


def _build_svg_drawdown(values: list[float], *, width: int = 760, height: int = 120) -> str:
    """生成内联 SVG 水下回撤面积图。"""
    dd = _compute_drawdown(values)
    if len(dd) < 2:
        return ""
    pad_x, pad_y = 48, 14
    plot_w = width - pad_x * 2
    plot_h = height - pad_y * 2
    max_dd = max(dd)
    span = max_dd if max_dd > 0 else 0.01

    max_points = 180
    if len(dd) > max_points:
        step = (len(dd) - 1) / (max_points - 1)
        sampled = [dd[round(i * step)] for i in range(max_points)]
    else:
        sampled = dd

    coords = [
        f"{pad_x + (i / (len(sampled) - 1)) * plot_w:.1f},{pad_y + (v / span) * plot_h:.1f}"
        for i, v in enumerate(sampled)
    ]
    polyline = " ".join(coords)
    area = f"{pad_x:.1f},{pad_y:.1f} " + polyline + f" {pad_x + plot_w:.1f},{pad_y:.1f}"

    return (
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="策略水下回撤图">'
        f'<line x1="{pad_x}" y1="{pad_y}" x2="{width - pad_x}" y2="{pad_y}" class="grid-line"/>'
        f'<line x1="{pad_x}" y1="{pad_y + plot_h}" x2="{width - pad_x}" y2="{pad_y + plot_h}" class="grid-line"/>'
        f'<polygon points="{area}" fill="rgba(239,68,68,0.18)"/>'
        f'<polyline points="{polyline}" fill="none" stroke="#ef4444" stroke-width="1.6"/>'
        f'<text x="{pad_x - 6}" y="{pad_y + 4}" text-anchor="end" class="axis-label">0%</text>'
        f'<text x="{pad_x - 6}" y="{pad_y + plot_h + 4}" text-anchor="end" class="axis-label">-{max_dd * 100:.2f}%</text>'
        "</svg>"
    )


def render_pipeline_html_report(
    result: Any | None,
    *,
    strategy_name: str = "策略",
    symbol: str = "—",
    evaluation: dict[str, Any] | None = None,
    report_text: str = "",
    run_metadata: dict | None = None,
) -> str:
    """渲染自包含、零外部依赖的回测 HTML 报告。

    ``run_metadata`` 为可选的可复现元数据（run_id、implementation_hash、seed、
    数据版本/哈希、生成时间、git_commit 等）；默认 None 时页面输出与旧版本完全一致。
    """
    generated_at = _metadata_generated_at(
        run_metadata, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    )
    metadata_html = _build_metadata_html(run_metadata)
    evaluation = dict(evaluation or {})

    if result is None:
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{_esc(strategy_name)} - 回测报告</title>
<style>
  body{{margin:0;padding:32px;background:#0b0f14;color:#e6edf3;font-family:system-ui,-apple-system,"Microsoft YaHei",sans-serif}}
  .card{{max-width:720px;margin:0 auto;padding:24px;border:1px solid #243040;border-radius:12px;background:#121821}}
  h1{{margin:0 0 8px;font-size:20px}}
  p{{color:#93a3b8;line-height:1.6}}
</style>
</head>
<body>
  <div class="card">
    <h1>{_esc(strategy_name)}（{_esc(symbol)}）回测报告</h1>
    <p>生成时间：{_esc(generated_at)}</p>
    {metadata_html}
    <p>状态：无可用回测结果，无法生成绩效图表与交易明细。</p>
  </div>
</body>
</html>"""

    m = getattr(result, "metrics", None)
    net_profit = getattr(m, "net_profit", None)
    sharpe = getattr(m, "sharpe_ratio", None)
    max_dd = getattr(m, "max_drawdown", None)
    win_rate = getattr(m, "win_rate", None)
    trade_count = getattr(m, "trade_count", None)
    calmar = getattr(m, "calmar_ratio", None)

    equity_values = _extract_curve_values(getattr(result, "equity_curve", ()))
    curve_svg = _build_svg_curve(equity_values)
    dd_svg = _build_svg_drawdown(equity_values)

    score_labels = [
        ("correctness", "正确性"),
        ("profitability", "盈利能力"),
        ("drawdown_control", "回撤控制"),
        ("stability", "稳定性"),
        ("robustness", "鲁棒性"),
        ("overall", "综合评分"),
    ]
    score_rows = "".join(
        f'<div class="score-row"><span>{_esc(label)}</span>'
        f'<div class="bar"><div class="bar-fill" style="width:{min(100, max(0, float(evaluation[key]) * 10)):.1f}%"></div></div>'
        f'<strong class="num">{_fmt_num(evaluation[key], 2)}</strong></div>'
        for key, label in score_labels
        if key in evaluation and isinstance(evaluation[key], (int, float))
    )
    scores_block = (
        f'<section class="panel"><h2>多维绩效评分（0–10）</h2><div class="score-grid">{score_rows}</div></section>'
        if score_rows
        else ""
    )

    trades = list(getattr(result, "trades", ()) or ())
    trade_rows = ""
    for idx, t in enumerate(trades[-20:], start=max(1, len(trades) - 19)):
        pnl = getattr(t, "net_pnl", 0.0)
        pnl_cls = "pos" if float(pnl) >= 0 else "neg"
        side = _esc(getattr(t, "side", getattr(t, "direction", "—")))
        entry = _fmt_num(getattr(t, "entry_price", None), 4)
        exit_p = _fmt_num(getattr(t, "exit_price", None), 4)
        trade_rows += (
            f"<tr><td class='num'>{idx}</td><td>{side}</td>"
            f"<td class='num'>{entry}</td><td class='num'>{exit_p}</td>"
            f"<td class='num {pnl_cls}'>{_fmt_num(pnl, 2)}</td></tr>"
        )
    trades_block = (
        f"""<section class="panel">
  <h2>最近交易明细（共 {len(trades)} 笔，展示末 {min(20, len(trades))} 笔）</h2>
  <div class="table-wrap"><table>
    <thead><tr><th>#</th><th>方向</th><th>开仓价</th><th>平仓价</th><th>净盈亏</th></tr></thead>
    <tbody>{trade_rows}</tbody>
  </table></div>
</section>"""
        if trade_rows
        else ""
    )

    text_block = (
        f'<section class="panel"><h2>文本报告摘要</h2><pre>{_esc(report_text)}</pre></section>'
        if report_text
        else ""
    )

    profit_cls = "pos" if (net_profit is not None and float(net_profit) >= 0) else "neg"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{_esc(strategy_name)} - inv-quant-trader 回测报告</title>
<style>
  :root{{--bg:#0b0f14;--card:#121821;--line:#243040;--text:#e6edf3;--muted:#93a3b8;--accent:#3b82f6;--pos:#10b981;--neg:#ef4444}}
  *{{box-sizing:border-box}}
  body{{margin:0;padding:24px;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
  .wrap{{max-width:1100px;margin:0 auto;display:flex;flex-direction:column;gap:16px}}
  header{{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;border-bottom:1px solid var(--line);padding-bottom:12px;flex-wrap:wrap}}
  h1{{margin:0;font-size:20px}}
  h2{{margin:0 0 12px;font-size:15px;border-left:3px solid var(--accent);padding-left:8px}}
  .meta{{color:var(--muted);font-size:12px}}
  .run-meta{{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;margin-top:6px;font-size:11px;color:var(--muted)}}
  .run-meta .meta-title{{color:var(--muted);font-weight:600}}
  .run-meta .meta-kv{{display:inline-flex;gap:4px;align-items:baseline}}
  .run-meta .meta-k{{color:#6b7a8d}}
  .run-meta .meta-v{{font-family:ui-monospace,"SF Mono",Consolas,monospace;word-break:break-all}}
  .run-meta .meta-sep{{color:#3a4757}}
  .kpi-grid{{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:10px}}
  .kpi{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}}
  .kpi-label{{color:var(--muted);font-size:11px;margin-bottom:6px}}
  .kpi-val{{font-size:20px;font-weight:700}}
  .panel{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;break-inside:avoid}}
  .num{{font-family:ui-monospace,"SF Mono",Consolas,monospace;font-variant-numeric:tabular-nums}}
  .pos{{color:var(--pos)}}.neg{{color:var(--neg)}}
  .chart-svg{{width:100%;height:auto;display:block}}
  .grid-line{{stroke:var(--line);stroke-dasharray:3 3;stroke-width:1}}
  .axis-label{{fill:var(--muted);font-size:10px;font-family:ui-monospace,Consolas,monospace}}
  .empty-chart{{padding:28px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:8px}}
  .score-grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 24px}}
  .score-row{{display:grid;grid-template-columns:72px 1fr 44px;align-items:center;gap:10px;font-size:13px}}
  .bar{{height:8px;border-radius:99px;background:rgba(100,116,139,0.22);overflow:hidden}}
  .bar-fill{{height:100%;background:var(--accent);border-radius:99px}}
  .table-wrap{{overflow-x:auto}}
  table{{width:100%;border-collapse:collapse;font-size:13px}}
  th,td{{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left}}
  th{{color:var(--muted);font-weight:600}}
  pre{{margin:0;white-space:pre-wrap;font-size:12px;color:var(--text);font-family:ui-monospace,Consolas,monospace;line-height:1.55}}
  footer{{color:var(--muted);font-size:11px;text-align:center;padding-top:4px}}
  @media(max-width:900px){{.kpi-grid{{grid-template-columns:repeat(3,minmax(0,1fr))}}.score-grid{{grid-template-columns:1fr}}}}
  @media(max-width:560px){{.kpi-grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
  @media print{{:root{{--bg:#fff;--card:#fff;--line:#cbd5e1;--text:#0f172a;--muted:#475569;--pos:#047857;--neg:#b91c1c}}body{{padding:0}}.panel,.kpi{{break-inside:avoid;page-break-inside:avoid}}}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>{_esc(strategy_name)} · {_esc(symbol)}</h1>
      <div class="meta">inv-quant-trader 流水线回测报告（离线自包含，零外部依赖）</div>
      {metadata_html}
    </div>
    <div class="meta num">生成时间：{_esc(generated_at)}</div>
  </header>

  <section class="kpi-grid">
    <div class="kpi"><div class="kpi-label">净收益</div><div class="kpi-val num {profit_cls}">{_fmt_num(net_profit, 2)}</div></div>
    <div class="kpi"><div class="kpi-label">夏普比率</div><div class="kpi-val num">{_fmt_num(sharpe, 2)}</div></div>
    <div class="kpi"><div class="kpi-label">最大回撤</div><div class="kpi-val num neg">{_fmt_pct(max_dd)}</div></div>
    <div class="kpi"><div class="kpi-label">胜率</div><div class="kpi-val num">{_fmt_pct(win_rate, 1)}</div></div>
    <div class="kpi"><div class="kpi-label">交易笔数</div><div class="kpi-val num">{_fmt_num(trade_count, 0)}</div></div>
    <div class="kpi"><div class="kpi-label">Calmar 比率</div><div class="kpi-val num">{_fmt_num(calmar, 2)}</div></div>
  </section>

  <section class="panel">
    <h2>净值曲线与水下回撤</h2>
    {curve_svg}
    {dd_svg}
  </section>

  {scores_block}
  {trades_block}
  {text_block}

  <footer>本报告由 inv/pipeline/html_report.py 自动生成，仅供研究复盘与演示参考，不构成实盘交易建议。</footer>
</div>
</body>
</html>"""


__all__ = ["render_pipeline_html_report"]
