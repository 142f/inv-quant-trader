"""生成 v0.1 收口交付 HTML 报告（单文件自包含，无外部依赖）。

用法：py -3.10 scripts/生成v0.1报告.py
输入：reports/v0.1对照回测/对照回测结果.json
输出：reports/v0.1对照回测/inv-quant-trader_v0.1收口交付报告_20261231.html
"""

from __future__ import annotations

import html
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "v0.1对照回测"
DATA = json.loads((OUT / "对照回测结果.json").read_text(encoding="utf-8"))

ASSET_LABELS = {
    "BTC": "BTC/USD D1（CURATED）",
    "ETH": "ETH/USD D1（CURATED）",
    "XAU_DUKAS": "XAUUSD_DUKAS D1（长历史探索性）",
    "XAUUSDC": "XAUUSDC D1（独立来源探索性）",
}
CONFIG_LABELS = {
    "breakout_tp2": "A · breakout 固定止盈 2.0",
    "breakout_no_tp": "B · breakout 关闭固定止盈",
    "turtle_20_10": "C1 · turtle 20/10",
    "turtle_55_20": "C2 · turtle 55/20",
}


def pct(value, digits=1):
    if value is None:
        return "—"
    return f"{float(value) * 100:.{digits}f}%"


def num(value, digits=2):
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}"


def money(value, digits=0):
    if value is None:
        return "—"
    return f"{float(value):,.{digits}f}"


def metric_table(entries: list, profile_name: str, highlight: str | None = None) -> str:
    """渲染某资产、某资金口径下 4 组配置的指标对比表。"""
    rows = []
    for x in entries:
        block = x[profile_name]
        m = block["metrics"]
        sig = block["significance"]
        cls = ' class="row-hi"' if x["key"] == (highlight or "breakout_no_tp") else ""
        ret_cls = "pos" if m["total_return"] >= 0 else "neg"
        rows.append(
            f"<tr{cls}><td class='cfg'>{html.escape(CONFIG_LABELS.get(x['key'], x['key']))}</td>"
            f"<td>{m['trade_count']}</td><td>{pct(m['win_rate'])}</td>"
            f"<td class='{ret_cls}'>{pct(m['total_return'])}</td><td>{pct(m['annualized_return'],2)}</td>"
            f"<td class='neg'>{pct(m['max_drawdown'])}</td><td>{num(m['sharpe_ratio'])}</td>"
            f"<td>{num(m['calmar_ratio'])}</td><td>{num(m['profit_factor'])}</td>"
            f"<td>{num(m['expectancy'],1)}</td><td>{num(m['average_holding_hours'],1)}</td>"
            f"<td>{money(m['total_costs'])}</td><td>{pct(block['in_sample']['total_return'])}</td>"
            f"<td>{pct(block['out_of_sample']['total_return'])}</td>"
            f"<td>{num(sig['p_value'],3)}</td><td>{'是' if sig['significant'] else '否'}</td></tr>"
        )
    return (
        "<div class='table-wrap'><table class='metrics'><thead><tr>"
        "<th>配置</th><th>交易数</th><th>胜率</th><th>总收益</th><th>年化</th><th>最大回撤</th>"
        "<th>Sharpe</th><th>Calmar</th><th>盈亏比</th><th>期望/笔</th><th>持仓(h)</th><th>总成本</th>"
        "<th>IS收益</th><th>OOS收益</th><th>p值</th><th>DSR显著</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def sensitivity_table(asset: str) -> str:
    rows = DATA["sensitivity"][asset]
    best = max(rows, key=lambda r: r["sharpe_ratio"])
    cells = []
    for r in rows:
        hot = "cell-best" if r is best else ("cell-pos" if r["total_return"] > 0 else "cell-neg")
        cells.append(
            f"<tr><td>{r['lookback']}</td><td>{r['atr_mult']}</td>"
            f"<td class='{hot}'>{pct(r['total_return'])}</td><td class='neg'>{pct(r['max_drawdown'])}</td>"
            f"<td>{num(r['sharpe_ratio'])}</td><td>{num(r['calmar_ratio'])}</td>"
            f"<td>{num(r['profit_factor'])}</td><td>{r['trade_count']}</td></tr>"
        )
    return (
        "<div class='table-wrap'><table class='compact'><thead><tr><th>lookback</th><th>ATR 倍数</th>"
        "<th>总收益</th><th>最大回撤</th><th>Sharpe</th><th>Calmar</th><th>盈亏比</th><th>交易数</th>"
        "</tr></thead><tbody>" + "".join(cells) + "</tbody></table></div>"
    )


def dataset_table() -> str:
    rows = []
    for key, label in (("BTC_D1", "BTC D1"), ("ETH_D1", "ETH D1"),
                       ("XAU_DUKAS_D1", "XAUUSD_DUKAS D1"), ("XAUUSDC_D1", "XAUUSDC D1")):
        d = DATA["datasets"][key]
        gate = "CURATED（本次经探索性入口读取）" if d["quality_status"] == ["CURATED"] else "LEGACY_ONLY（探索性披露）"
        rows.append(
            f"<tr><td>{label}</td><td>{html.escape(str(d['source']))}</td><td>{d['start']} ~ {d['end']}</td>"
            f"<td>{d['rows']}</td><td>{gate}</td><td class='mono'>{d['sha256'][:16]}…</td></tr>"
        )
    return (
        "<div class='table-wrap'><table class='compact'><thead><tr><th>数据集</th><th>来源</th><th>区间</th>"
        "<th>K 线数</th><th>质量口径</th><th>SHA-256</th></tr></thead><tbody>"
        + "".join(rows) + "</tbody></table></div>"
    )


# 供前端图表的精简数据（保留全部指标与权益曲线，不内嵌逐笔交易，控制体积）
CHART_PAYLOAD = {}
for asset, entries in DATA["results"].items():
    CHART_PAYLOAD[asset] = {
        "label": ASSET_LABELS[asset],
        "profiles": {
            "scaled_100000": [
                {"key": x["key"], "label": CONFIG_LABELS[x["key"]],
                 "metrics": x["scaled_100000"]["metrics"],
                 "curve": x["scaled_100000"]["equity_curve"], "initial": 100000.0}
                for x in entries
            ],
            "standard_5000": [
                {"key": x["key"], "label": CONFIG_LABELS[x["key"]],
                 "metrics": x["standard_5000"]["metrics"],
                 "curve": x["standard_5000"]["equity_curve"], "initial": 5000.0}
                for x in entries
            ],
        },
    }

# 数据驱动的表格
TABLES = {}
for asset in ("BTC", "ETH", "XAU_DUKAS", "XAUUSDC"):
    TABLES[asset] = {
        "scaled_100000": metric_table(DATA["results"][asset], "scaled_100000", "breakout_no_tp"),
        "standard_5000": metric_table(DATA["results"][asset], "standard_5000", "breakout_no_tp"),
    }

BTC_SCALED = DATA["results"]["BTC"]
ETH_SCALED = DATA["results"]["ETH"]
XAU_LONG = DATA["results"]["XAU_DUKAS"]
XAU_IND = DATA["results"]["XAUUSDC"]


def by_key(entries, key):
    return next(x for x in entries if x["key"] == key)


def val(asset_entries, key, field, profile="scaled_100000"):
    return by_key(asset_entries, key)[profile]["metrics"][field]


btc_b = by_key(BTC_SCALED, "breakout_no_tp")["scaled_100000"]
eth_b = by_key(ETH_SCALED, "breakout_no_tp")["scaled_100000"]
btc_a = by_key(BTC_SCALED, "breakout_tp2")["scaled_100000"]
eth_a = by_key(ETH_SCALED, "breakout_tp2")["scaled_100000"]
xau_ind_b = by_key(XAU_IND, "breakout_no_tp")["scaled_100000"]
xau_long_b = by_key(XAU_LONG, "breakout_no_tp")["scaled_100000"]
xau_long_t55 = by_key(XAU_LONG, "turtle_55_20")["scaled_100000"]
xau_ind_t55 = by_key(XAU_IND, "turtle_55_20")["scaled_100000"]

HASH = DATA["implementation_hash"][:16]

HTML = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>inv-quant-trader v0.1 收口交付报告</title>
<style>
:root {{
  --ink:#14212b; --muted:#5b6b78; --line:#dfe6ea; --bg:#f3f0e9; --card:#ffffff;
  --navy:#1f3a52; --green:#1c7c54; --red:#b23a48; --amber:#b8731a; --soft:#e9eef1;
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink);
  font-family:"Noto Sans SC","PingFang SC","Microsoft YaHei",system-ui,sans-serif; line-height:1.65; }}
.wrap {{ max-width:1180px; margin:0 auto; padding:32px 22px 64px; }}
header.hero {{ background:linear-gradient(135deg,#162c3d 0%,#24455e 100%); color:#f8f5ee;
  border-radius:18px; padding:38px 40px; box-shadow:0 16px 40px rgba(22,44,61,.22); }}
.hero h1 {{ font-family:"Noto Serif SC","Songti SC",serif; font-size:clamp(26px,4vw,40px);
  margin:0 0 10px; letter-spacing:.5px; }}
.hero p.sub {{ margin:0 0 18px; color:#cfdde7; font-size:15px; }}
.hero .chips {{ display:flex; flex-wrap:wrap; gap:8px; }}
.chip {{ background:rgba(255,255,255,.1); border:1px solid rgba(255,255,255,.22);
  padding:4px 12px; border-radius:999px; font-size:12.5px; color:#eef4f8; }}
nav.toc {{ display:flex; flex-wrap:wrap; gap:8px; margin:20px 0 6px; }}
nav.toc a {{ text-decoration:none; color:var(--navy); background:#fff; border:1px solid var(--line);
  padding:5px 12px; border-radius:8px; font-size:13px; }}
section {{ background:var(--card); border:1px solid var(--line); border-radius:14px;
  padding:26px 28px; margin-top:22px; box-shadow:0 6px 18px rgba(20,33,43,.04); }}
h2 {{ font-family:"Noto Serif SC","Songti SC",serif; font-size:22px; margin:0 0 14px;
  padding-bottom:10px; border-bottom:2px solid var(--soft); }}
h3 {{ font-size:16px; margin:22px 0 10px; color:var(--navy); }}
p {{ margin:8px 0; font-size:14.5px; }}
.lead {{ font-size:15.5px; color:#263b4a; }}
.grid {{ display:grid; gap:14px; }}
.g3 {{ grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); }}
.g2 {{ grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); }}
.kpi {{ background:#f8f9f8; border:1px solid var(--line); border-left:4px solid var(--navy);
  border-radius:10px; padding:14px 16px; }}
.kpi .label {{ font-size:12px; color:var(--muted); }}
.kpi .value {{ font-size:22px; font-weight:700; margin:4px 0; }}
.kpi .note {{ font-size:12px; color:var(--muted); }}
.kpi.good {{ border-left-color:var(--green); }} .kpi.warn {{ border-left-color:var(--amber); }}
.kpi.bad {{ border-left-color:var(--red); }}
.table-wrap {{ overflow-x:auto; margin:10px 0 4px; }}
table {{ border-collapse:collapse; width:100%; font-size:13px; }}
th, td {{ padding:8px 9px; border-bottom:1px solid var(--line); text-align:right; white-space:nowrap; }}
th {{ background:#f1f4f6; color:#334a5c; font-weight:600; }}
td.cfg, th:first-child, td:first-child {{ text-align:left; }}
tbody tr:hover {{ background:#fafbfb; }}
tr.row-hi td {{ background:#eef7f2; font-weight:600; }}
td.pos {{ color:var(--green); font-weight:600; }} td.neg {{ color:var(--red); }}
.compact th, .compact td {{ text-align:center; }}
.compact td:first-child, .compact th:first-child {{ text-align:center; }}
.cell-pos {{ background:#eaf5ef; color:var(--green); font-weight:600; }}
.cell-neg {{ background:#fbeeee; color:var(--red); }}
.cell-best {{ background:#dcefe4; color:#145c3d; font-weight:700; }}
.mono {{ font-family:ui-monospace,Consolas,monospace; font-size:12px; }}
.pill {{ display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:600; }}
.ok {{ background:#e3f2e9; color:#145c3d; }} .warnp {{ background:#fbf0dd; color:#85510f; }}
.badp {{ background:#fae6e8; color:#8d2734; }}
.quote {{ border-left:4px solid var(--amber); background:#fdf8ee; padding:12px 16px;
  border-radius:0 10px 10px 0; margin:12px 0; font-size:14px; }}
.risk {{ border-left-color:var(--red); background:#fcf1f2; }}
.goodq {{ border-left-color:var(--green); background:#f0f8f3; }}
code {{ background:#eef2f4; padding:1px 6px; border-radius:5px; font-size:12.5px;
  font-family:ui-monospace,Consolas,monospace; }}
ul, ol {{ margin:8px 0; padding-left:22px; font-size:14.5px; }}
li {{ margin:5px 0; }}
.tabs {{ display:flex; flex-wrap:wrap; gap:6px; margin:12px 0 4px; }}
.tab-btn {{ border:1px solid var(--line); background:#fff; color:var(--navy); padding:6px 14px;
  border-radius:8px; cursor:pointer; font-size:13px; }}
.tab-btn.active {{ background:var(--navy); color:#fff; border-color:var(--navy); }}
.tab-panel {{ display:none; }} .tab-panel.active {{ display:block; }}
.chart-box {{ position:relative; background:#fbfcfc; border:1px solid var(--line); border-radius:10px;
  padding:12px; margin-top:12px; }}
.chart-box svg {{ width:100%; height:auto; display:block; }}
.legend {{ display:flex; flex-wrap:wrap; gap:12px; font-size:12.5px; margin:4px 0 6px; }}
.legend span {{ display:inline-flex; align-items:center; gap:5px; }}
.legend i {{ display:inline-block; width:16px; height:3px; border-radius:2px; }}
.hint {{ font-size:12.5px; color:var(--muted); }}
footer {{ margin-top:24px; color:var(--muted); font-size:12.5px; text-align:center; }}
@media print {{
  body {{ background:#fff; }} section {{ box-shadow:none; break-inside:avoid; }}
  nav.toc {{ display:none; }} .tab-panel {{ display:block !important; }}
}}
</style>
</head>
<body>
<div class="wrap">
<header class="hero">
  <h1>inv-quant-trader v0.1 收口交付报告</h1>
  <p class="sub">审计问题修正 · 策略层归档瘦身 · BTC 三组 A/B 对照回测 · ETH 过拟合验证 · XAU 跨市场盲测 · MT5 模拟盘对账</p>
  <div class="chips">
    <span class="chip">日期 2026-12-31</span>
    <span class="chip">实现哈希 {HASH}…</span>
    <span class="chip">主干 199 passed · 归档 32 passed</span>
    <span class="chip">标签 pre-v0.1-slim → v0.1-slim</span>
    <span class="chip">模拟账户 DEMO · 仅对账</span>
  </div>
</header>

<nav class="toc">
  <a href="#exec">执行摘要</a><a href="#audit">审计修正与归档</a><a href="#method">数据与方法</a>
  <a href="#results">对照回测结果</a><a href="#overfit">ETH 过拟合验证</a><a href="#xau">XAU 盲测</a>
  <a href="#recon">模拟盘对账</a><a href="#decision">结论与推荐</a><a href="#git">Git 与交付物</a>
</nav>

<section id="exec">
  <h2>一、执行摘要</h2>
  <p class="lead"><b>推荐版本：B 组 <code>breakout</code> + 关闭固定止盈（<code>breakout_take_profit_mult=None</code>）</b>，仅作为 v0.1 的 Paper / 模拟盘观察候选；<b>暂不部署 XAU，不开启实盘门禁</b>。所有配置在多重检验校正后均未达到统计显著（DSR 低于 0.95 阈值，p 值多大于 0.05），当前只能视为“工程可复现的边际正期望”，不能当作已证明的稳定 alpha。</p>
  <div class="grid g3">
    <div class="kpi good"><div class="label">BTC · 推荐版 B（放大资金口径）</div><div class="value">{pct(btc_b['metrics']['total_return'])}</div><div class="note">最大回撤 {pct(btc_b['metrics']['max_drawdown'])} · Sharpe {num(btc_b['metrics']['sharpe_ratio'])} · 盈亏比 {num(btc_b['metrics']['profit_factor'])}</div></div>
    <div class="kpi good"><div class="label">ETH · 同规则独立验证</div><div class="value">{pct(eth_b['metrics']['total_return'])}</div><div class="note">最大回撤 {pct(eth_b['metrics']['max_drawdown'])} · Sharpe {num(eth_b['metrics']['sharpe_ratio'])} · 盈亏比 {num(eth_b['metrics']['profit_factor'])}</div></div>
    <div class="kpi bad"><div class="label">XAU 独立来源盲测（B 组）</div><div class="value">{pct(xau_ind_b['metrics']['total_return'])}</div><div class="note">最大回撤 {pct(xau_ind_b['metrics']['max_drawdown'])} · Sharpe {num(xau_ind_b['metrics']['sharpe_ratio'])} · 跨市场失败</div></div>
    <div class="kpi"><div class="label">MT5 模拟盘工程链路</div><div class="value">全部通过</div><div class="note">最小手数开仓→改止损→平仓闭环；D1/H4 四范围周期对账完成</div></div>
  </div>
  <div class="quote goodq"><b>核心结论：</b>①关闭突破策略固定止盈在 BTC 与 ETH 上均提高了总收益、Sharpe 与盈亏比（BTC {pct(btc_a['metrics']['total_return'])}→{pct(btc_b['metrics']['total_return'])}，ETH {pct(eth_a['metrics']['total_return'])}→{pct(eth_b['metrics']['total_return'])}），代价是 BTC 最大回撤由 {pct(btc_a['metrics']['max_drawdown'])} 升至 {pct(btc_b['metrics']['max_drawdown'])}；②海龟 20/10 在 BTC 收益最高（{pct(val(BTC_SCALED,'turtle_20_10','total_return'))}）但回撤与 OOS 稳定性不及 B；海龟 55/20 在 ETH 最好却在 BTC 最弱，不稳健；③18 组参数邻域扰动全部为正，未见参数尖峰；④小账户 5000 美元下 0.01 最小手数显著压制了 2024 年后 BTC/XAU 的交易次数，必须在实盘前解决仓位规模问题。</div>
</section>

<section id="audit">
  <h2>二、审计修正落点与 v0.1 策略精简</h2>
  <h3>2.1 已提交的审计修正（检查点 <code>f348751</code>，标签 <code>pre-v0.1-slim</code>）</h3>
  <ul>
    <li><b>数据门禁与统计验证：</b><code>inv/历史行情.py</code> 新增 <code>evaluate_quality_gate</code> 严格拒绝 <code>LEGACY_ONLY / RAW_SOURCE_UNAVAILABLE</code>；新增 <code>inv/backtest/statistics.py</code>（t 检验、bootstrap CI、置换检验、PSR/DSR、BH 校正）；绩效指标补充最大回撤持续期、最大连亏、VaR95、偏度、峰度；优化器新增滚动 Walk-Forward 与 OOS  stitching；实验记录增加运行清单；<code>策略研究.py</code> 接入门禁与多重检验。</li>
    <li><b>策略与因子增强（已归档保留）：</b>新增外部因子加载与严格后向对齐、RSI/EMA/MACD/量能/带宽/已实现波动特征、regime 确认/冷却、HTF 与因子门控、网格生命周期纯函数、分批止盈/保本/时间止损/检查点恢复；32 项测试随模块移入 <code>archive/tests/</code> 并保持全绿。</li>
    <li><b>风控与运维：</b>新增告警通道与运行指标；风控补充最低保证金水平 200%、保证金缓冲 20%、最大连亏 4、冷却 6 根、周末平仓、最大点差 50 点；实盘适配接入部分成交、有限重试、逐单 gross 重算与对账；新增运维部署说明；28 项测试。</li>
    <li><b>组合与工程化：</b>组合回放改为按配置权重分配资金桶并计算共享保证金与组合强平；HTML 报告支持运行元数据；CI 增加 3.10/3.11 矩阵与覆盖率；新增旧链路退役边界说明；13 项测试。</li>
  </ul>
  <h3>2.2 v0.1 策略层归档瘦身（提交 <code>94fbfae</code>）</h3>
  <p>只归档、不硬删：<code>inv/strategy/行情自适应.py</code>、<code>mean_reversion.py</code>、<code>grid_planner.py</code> 移入 <code>archive/inv/strategy/</code>，<code>tests/test_策略因子增强.py</code> 移入 <code>archive/tests/</code>；主干仅保留 <code>momentum</code> / <code>turtle</code> / <code>breakout</code>（过渡对照），新增统一构造工厂 <code>inv/strategy/factory.py</code>，清理 <code>donchian_turtle</code> 重复别名。详细清单见 <code>docs/v0.1策略归档清单.md</code>。</p>
  <div class="table-wrap"><table class="compact"><thead><tr><th>阶段</th><th>命令</th><th>结果</th></tr></thead><tbody>
    <tr><td>精简后主干全量回归</td><td class="mono">py -3.10 -m pytest -q</td><td><span class="pill ok">199 passed, 3 subtests passed</span></td></tr>
    <tr><td>归档策略测试单独复核</td><td class="mono">py -3.10 -m pytest -q archive/tests/test_策略因子增强.py</td><td><span class="pill ok">32 passed</span></td></tr>
    <tr><td>回测前基线</td><td class="mono">py -3.10 -m pytest -q</td><td>231 passed（199 主干 + 32 归档）</td></tr>
  </tbody></table></div>
  <p class="hint">补充修正（提交 <code>c030fae</code>）：<code>inv/历史行情.py</code> 优先使用权威索引 <code>研究目录_v3.sqlite3</code>，避免把迁移备份库误判为“索引不唯一”；为 <code>BreakoutStrategy</code> / <code>MomentumStrategy</code> 补充 <code>family</code> 属性，满足实盘适配层持仓隔离与网格账户校验。</p>
</section>

<section id="method">
  <h2>三、回测数据、口径与方法</h2>
  <h3>3.1 数据集</h3>
  {dataset_table()}
  <div class="quote risk"><b>数据门禁披露：</b>研究目录严格门禁当前被 <code>BTC/H4、ETH/H4、XAU/D1、XAU/H4</code> 的 <code>LEGACY_ONLY</code> 标记阻断；本报告 BTC/ETH D1（原始质量状态 CURATED，无禁止性标记）与两个 LEGACY_ONLY 的 XAU 来源均通过 <code>load_history(require_curated=False)</code> 读取并显式披露，仅用于本轮探索性对照，<b>不构成封存验收或来源通过结论</b>。</div>
  <h3>3.2 统一成本与执行口径</h3>
  <ul>
    <li>成本：手续费 0.05%、滑点 0.05%（压力测试 3 倍滑点未纳入本轮）、点差 BTC/ETH 0.05% / XAU 0.02%、资金费率每日 BTC/ETH 0.05% / XAU 0.02%、<code>trailing_atr=3</code>，与研究脚本 <code>策略研究.costs</code> 完全一致。</li>
    <li>执行：严格因果——“当前闭合 K 线计算信号 → 下一根开盘成交”；单边/反向信号、止损止盈与风险强平由 <code>BacktestEngine + TradingSession</code> 统一处理。</li>
    <li>资金口径：<b>standard_5000</b> 与研究脚本一致（初始 5000）；<b>scaled_100000</b> 初始 10 万，用于消除 0.01 最小手数约束。下文的横向对比默认使用放大口径，标准口径完整结果保留在同一表格切换中。</li>
    <li>切分：IS = 前 70% K 线，OOS = 后 30%；OOS 仅用 IS 末尾 200 根做指标预热，不提前读取 OOS 收益。</li>
  </ul>
  <div class="quote"><b>最小手数约束（重要发现）：</b>初始 5000、单笔风险 1%（约 50 美元）时，BTC 价格进入 6 万–12 万美元区间、2×ATR 止损约数千美元，按风险预算算出的手数低于 0.01 手，导致 BTC 2021、2025 年交易为 0；XAU 同样在后期几乎不成交。标准口径的 OOS 交易数仅 0–5 笔，无法支撑 A/B 结论，因此同时报告 10 万放大口径。该问题不影响策略逻辑本身，但直接影响小资金实盘的可行性。</div>
</section>

<section id="results">
  <h2>四、BTC 三组 A/B 对照回测与 ETH 验证结果</h2>
  <div class="tabs" id="assetTabs">
    <button class="tab-btn active" data-asset="BTC">BTC D1</button>
    <button class="tab-btn" data-asset="ETH">ETH D1</button>
    <button class="tab-btn" data-asset="XAU_DUKAS">XAU 长历史</button>
    <button class="tab-btn" data-asset="XAUUSDC">XAU 独立来源</button>
  </div>
  <div class="tabs" id="profileTabs">
    <button class="tab-btn active" data-profile="scaled_100000">放大口径 100,000（主对比）</button>
    <button class="tab-btn" data-profile="standard_5000">标准口径 5,000（研究脚本口径）</button>
  </div>
  <div id="metricTables"></div>
  <div class="chart-box">
    <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;align-items:center">
      <b id="curveTitle">权益曲线（归一化为收益率 %）</b>
      <span class="hint">横轴：日期；纵轴：相对初始权益的累计收益率</span>
    </div>
    <div class="legend" id="curveLegend"></div>
    <div id="curveChart"></div>
  </div>
  <p class="hint">表格中高亮行为推荐版本 B；IS/OOS 列为同口径下的样本内/样本外总收益。显著性 p 值来自 16 次试验的置换检验，DSR 显著列为经过 Deflated Sharpe 校正后的结论。</p>

  <h3>4.1 BTC 三组 A/B 的核心对比（放大口径 100,000）</h3>
  <div class="table-wrap"><table class="compact"><thead><tr><th>版本</th><th>交易数</th><th>总收益</th><th>最大回撤</th><th>Sharpe</th><th>Calmar</th><th>盈亏比</th><th>期望/笔</th><th>IS / OOS 收益</th></tr></thead><tbody>
    <tr><td>A · breakout 固定止盈 2.0</td><td>{btc_a['metrics']['trade_count']}</td><td class="pos">{pct(btc_a['metrics']['total_return'])}</td><td class="neg">{pct(btc_a['metrics']['max_drawdown'])}</td><td>{num(btc_a['metrics']['sharpe_ratio'])}</td><td>{num(btc_a['metrics']['calmar_ratio'])}</td><td>{num(btc_a['metrics']['profit_factor'])}</td><td>{num(btc_a['metrics']['expectancy'],1)}</td><td>{pct(btc_a['in_sample']['total_return'])} / {pct(btc_a['out_of_sample']['total_return'])}</td></tr>
    <tr class="row-hi"><td>B · breakout 关闭固定止盈</td><td>{btc_b['metrics']['trade_count']}</td><td class="pos">{pct(btc_b['metrics']['total_return'])}</td><td class="neg">{pct(btc_b['metrics']['max_drawdown'])}</td><td>{num(btc_b['metrics']['sharpe_ratio'])}</td><td>{num(btc_b['metrics']['calmar_ratio'])}</td><td>{num(btc_b['metrics']['profit_factor'])}</td><td>{num(btc_b['metrics']['expectancy'],1)}</td><td>{pct(btc_b['in_sample']['total_return'])} / {pct(btc_b['out_of_sample']['total_return'])}</td></tr>
    <tr><td>C1 · turtle 20/10</td><td>{val(BTC_SCALED,'turtle_20_10','trade_count')}</td><td class="pos">{pct(val(BTC_SCALED,'turtle_20_10','total_return'))}</td><td class="neg">{pct(val(BTC_SCALED,'turtle_20_10','max_drawdown'))}</td><td>{num(val(BTC_SCALED,'turtle_20_10','sharpe_ratio'))}</td><td>{num(val(BTC_SCALED,'turtle_20_10','calmar_ratio'))}</td><td>{num(val(BTC_SCALED,'turtle_20_10','profit_factor'))}</td><td>{num(val(BTC_SCALED,'turtle_20_10','expectancy'),1)}</td><td>{pct(by_key(BTC_SCALED,'turtle_20_10')['scaled_100000']['in_sample']['total_return'])} / {pct(by_key(BTC_SCALED,'turtle_20_10')['scaled_100000']['out_of_sample']['total_return'])}</td></tr>
    <tr><td>C2 · turtle 55/20</td><td>{val(BTC_SCALED,'turtle_55_20','trade_count')}</td><td class="pos">{pct(val(BTC_SCALED,'turtle_55_20','total_return'))}</td><td class="neg">{pct(val(BTC_SCALED,'turtle_55_20','max_drawdown'))}</td><td>{num(val(BTC_SCALED,'turtle_55_20','sharpe_ratio'))}</td><td>{num(val(BTC_SCALED,'turtle_55_20','calmar_ratio'))}</td><td>{num(val(BTC_SCALED,'turtle_55_20','profit_factor'))}</td><td>{num(val(BTC_SCALED,'turtle_55_20','expectancy'),1)}</td><td>{pct(by_key(BTC_SCALED,'turtle_55_20')['scaled_100000']['in_sample']['total_return'])} / {pct(by_key(BTC_SCALED,'turtle_55_20')['scaled_100000']['out_of_sample']['total_return'])}</td></tr>
  </tbody></table></div>
  <ul>
    <li><b>固定止盈的取舍：</b>A→B 在 BTC 上总收益由 {pct(btc_a['metrics']['total_return'])} 提升至 {pct(btc_b['metrics']['total_return'])}，盈亏比 {num(btc_a['metrics']['profit_factor'])}→{num(btc_b['metrics']['profit_factor'])}，平均持仓 {num(btc_a['metrics']['average_holding_hours'],1)}h→{num(btc_b['metrics']['average_holding_hours'],1)}h，说明固定 2×ATR 止盈截断了趋势段的盈利尾部；同时最大回撤由 {pct(btc_a['metrics']['max_drawdown'])} 升至 {pct(btc_b['metrics']['max_drawdown'])}，交易数从 {btc_a['metrics']['trade_count']} 降到 {btc_b['metrics']['trade_count']}。</li>
    <li><b>海龟版本：</b>20/10 在 BTC 总收益最高（{pct(val(BTC_SCALED,'turtle_20_10','total_return'))}）但回撤 {pct(val(BTC_SCALED,'turtle_20_10','max_drawdown'))}、Sharpe {num(val(BTC_SCALED,'turtle_20_10','sharpe_ratio'))} 不如 B；55/20 总收益与 Sharpe 均为四组最低，但 OOS 表现最好（{pct(by_key(BTC_SCALED,'turtle_55_20')['scaled_100000']['out_of_sample']['total_return'])}）。</li>
    <li><b>标准 5000 口径：</b>B 组总收益 {pct(by_key(BTC_SCALED,'breakout_no_tp')['standard_5000']['metrics']['total_return'])}、最大回撤 {pct(by_key(BTC_SCALED,'breakout_no_tp')['standard_5000']['metrics']['max_drawdown'])}、{by_key(BTC_SCALED,'breakout_no_tp')['standard_5000']['metrics']['trade_count']} 笔；与放大口径排序基本一致，但 2024 年后交易被最小手数压制，OOS 仅 {by_key(BTC_SCALED,'breakout_no_tp')['standard_5000']['out_of_sample']['trade_count']} 笔，不宜单独作为结论依据。</li>
  </ul>
  <h3>4.2 ETH 同规则验证（多标的工程校验）</h3>
  <p>使用与 BTC 完全相同的 4 组配置与成本口径在 ETH D1 上运行：B 组总收益 {pct(eth_b['metrics']['total_return'])}、最大回撤 {pct(eth_b['metrics']['max_drawdown'])}、Sharpe {num(eth_b['metrics']['sharpe_ratio'])}、盈亏比 {num(eth_b['metrics']['profit_factor'])}，全面优于 A（{pct(eth_a['metrics']['total_return'])} / {pct(eth_a['metrics']['max_drawdown'])} / Sharpe {num(eth_a['metrics']['sharpe_ratio'])} / PF {num(eth_a['metrics']['profit_factor'])}）。海龟 55/20 在 ETH 上表现最好（收益 {pct(val(ETH_SCALED,'turtle_55_20','total_return'))}、Sharpe {num(val(ETH_SCALED,'turtle_55_20','sharpe_ratio'))}、回撤 {pct(val(ETH_SCALED,'turtle_55_20','max_drawdown'))}），但在 BTC 上最弱，说明其优势对品种敏感，存在过拟合风险，不作为统一推荐。</p>
</section>

<section id="overfit">
  <h2>五、ETH 微调过拟合检查：参数邻域敏感性</h2>
  <p>针对推荐版本 B（<code>breakout_no_tp</code>），在 BTC 与 ETH 上同时测试 <code>breakout_lookback</code> ∈ {{15, 20, 25}} × <code>breakout_atr_mult</code> ∈ {{1.5, 2.0, 2.5}} 共 9 组邻域参数（放大口径 100,000，固定止盈关闭）：</p>
  <div class="grid g2">
    <div><h3>BTC 邻域矩阵（9/9 正收益：12.3% ~ 31.1%）</h3>{sensitivity_table('BTC')}</div>
    <div><h3>ETH 邻域矩阵（9/9 正收益：8.6% ~ 16.9%）</h3>{sensitivity_table('ETH')}</div>
  </div>
  <div class="quote goodq"><b>判断：</b>两组资产 18/18 邻域组合全部正收益，最优区域均落在相邻参数格点（BTC 的 Sharpe 最优为 lookback=25/ATR=1.5，ETH 为 lookback=15/ATR=1.5，收益最优均在 ATR=1.5 一侧），不存在只有单点有效、邻域崩塌的“刀锋”过拟合。但 BTC 与 ETH 的最优格点并不一致，且二者共享同一段 2017–2026 市场周期，<b>不能替代独立样本外数据</b>；该检查仅说明参数选择具有平台稳健性。</div>
</section>

<section id="xau">
  <h2>六、XAU 跨市场盲测</h2>
  <p>锁定 BTC 选出的版本（B 组 breakout 关闭固定止盈）不做任何调参，直接用于 XAU 两个来源；同时列出其他三组作为透明参照。XAU 数据均为 LEGACY_ONLY，按探索性披露。</p>
  <div class="table-wrap"><table class="compact"><thead><tr><th>配置</th><th>XAUUSD_DUKAS（2005–2026）总收益</th><th>最大回撤</th><th>Sharpe</th><th>交易数</th><th>XAUUSDC（2018–2026）总收益</th><th>最大回撤</th><th>Sharpe</th><th>交易数</th></tr></thead><tbody>
    {''.join(f"<tr><td>{html.escape(CONFIG_LABELS[x['key']])}</td><td class='{'pos' if x['scaled_100000']['metrics']['total_return']>0 else 'neg'}'>{pct(x['scaled_100000']['metrics']['total_return'])}</td><td>{pct(x['scaled_100000']['metrics']['max_drawdown'])}</td><td>{num(x['scaled_100000']['metrics']['sharpe_ratio'])}</td><td>{x['scaled_100000']['metrics']['trade_count']}</td><td class='{'pos' if y['scaled_100000']['metrics']['total_return']>0 else 'neg'}'>{pct(y['scaled_100000']['metrics']['total_return'])}</td><td>{pct(y['scaled_100000']['metrics']['max_drawdown'])}</td><td>{num(y['scaled_100000']['metrics']['sharpe_ratio'])}</td><td>{y['scaled_100000']['metrics']['trade_count']}</td></tr>" for x, y in zip(XAU_LONG, XAU_IND))}
  </tbody></table></div>
  <div class="quote risk"><b>盲测结论：</b>推荐版本 B 在 XAUUSD_DUKAS 上为 {pct(xau_long_b['metrics']['total_return'])}（回撤 {pct(xau_long_b['metrics']['max_drawdown'])}），在独立来源 XAUUSDC 上为 {pct(xau_ind_b['metrics']['total_return'])}（回撤 {pct(xau_ind_b['metrics']['max_drawdown'])}）；A 组在独立来源上为 -11.2%，所有版本均无稳定正收益。即使相对最好的 turtle_55_20，也只是 DUKAS {pct(xau_long_t55['metrics']['total_return'])} / XAUUSDC {pct(xau_ind_t55['metrics']['total_return'])}，且 DUKAS 上 IS 为负、靠 OOS 翻正，不构成跨市场稳健证据。<b>结论：v0.1 趋势/突破体系暂不用于 XAU。</b></div>
</section>

<section id="recon">
  <h2>七、MT5 模拟盘工程冒烟与每日对账</h2>
  <p>账户确认：<span class="pill ok">MT5 DEMO（trade_mode=0）</span>，USD，杠杆 1:2000，对冲持仓模式；凭证仅从环境变量读取，未输出、未落盘。</p>
  <h3>7.1 短周期工程冒烟（最小手数全链路）</h3>
  <p>通过项目既有 <code>scripts/模拟盘链路验证.py</code>，直接在模拟账户用 <code>MT5Adapter / ExecutionService</code> 走“市价开仓 → 修改止损 → 市价平仓 → 对账”：</p>
  <div class="table-wrap"><table class="compact"><thead><tr><th>品种</th><th>手数</th><th>开仓回执</th><th>改止损回执</th><th>止损已更新</th><th>平仓回执</th><th>持仓已关闭</th><th>票据</th></tr></thead><tbody>
    <tr><td>BTCUSDm</td><td>0.01</td><td>10009 ok</td><td>10009 ok</td><td><span class="pill ok">true</span></td><td>10009 ok</td><td><span class="pill ok">true</span></td><td class="mono">3275367231</td></tr>
    <tr><td>XAUUSDm</td><td>0.01</td><td>10009 ok</td><td>10009 ok</td><td><span class="pill ok">true</span></td><td>10009 ok</td><td><span class="pill ok">true</span></td><td class="mono">3275367337</td></tr>
  </tbody></table></div>
  <p class="hint">冒烟前账户余额 2999.74 USD；两笔闭环后余额 2999.50 USD（点差/手续费成本约 0.24 USD），订单回执、持仓查询、状态持久化与执行日志全部一致。</p>

  <h3>7.2 选定版本（B：breakout 关闭固定止盈）D1 / H4 模拟盘对账</h3>
  <p>使用临时公开配置 <code>reports/v0.1对照回测/config_breakout_no_tp.json</code>（在公开配置基础上仅增加 <code>breakout_take_profit_mult: null</code>），通过 <code>交易运行.py --mode live --live-enabled --bypass-acceptance --family breakout</code> 在 DEMO 账户运行 4 个范围各 1 个周期：</p>
  <div class="table-wrap"><table class="compact"><thead><tr><th>范围</th><th>magic</th><th>周期状态</th><th>最新已处理 K 线（UTC）</th><th>本地挂起命令</th><th>执行日志条数</th><th>已处理成交</th><th>结论</th></tr></thead><tbody>
    <tr><td>BTC D1</td><td>261222</td><td><span class="pill ok">周期完成</span></td><td>2026-12-29 00:00</td><td>0</td><td>0</td><td>0</td><td>无新信号/无订单</td></tr>
    <tr><td>BTC H4</td><td>261222</td><td><span class="pill ok">周期完成</span></td><td>2026-12-30 12:00</td><td>0</td><td>0</td><td>0</td><td>无新信号/无订单</td></tr>
    <tr><td>XAU D1</td><td>261223</td><td><span class="pill ok">周期完成</span></td><td>2026-12-29 00:00</td><td>0</td><td>0</td><td>0</td><td>识别既有同 magic 持仓，未触发新单</td></tr>
    <tr><td>XAU H4</td><td>261223</td><td><span class="pill ok">周期完成</span></td><td>2026-12-30 12:00</td><td>0</td><td>0</td><td>0</td><td>识别既有同 magic 持仓，未触发新单</td></tr>
  </tbody></table></div>
  <div class="grid g3">
    <div class="kpi"><div class="label">账户余额 / 净值</div><div class="value">2999.50 / 3000.94</div><div class="note">USD · 保证金 1.76 · 保证金比例 170,508%</div></div>
    <div class="kpi warn"><div class="label">券商持仓（对账基准）</div><div class="value">1 笔</div><div class="note">XAUUSDm 空 0.01 手 · magic 261223 · 开仓 3528.236 · SL 3608.800 · TP 3384.777 · 浮盈 +1.44</div></div>
    <div class="kpi"><div class="label">挂单 / 未知订单</div><div class="value">0 / 0</div><div class="note">本地 pending_commands=0，四个状态文件均可读且风控未 halted</div></div>
  </div>
  <div class="quote risk"><b>对账结论与残余风险：</b>四个范围均完成“拉取已收盘 K 线 → 计算信号 → 同步持仓 → 更新状态”的完整周期；券商仅有一笔 XAUUSDm 空单（magic 261223，属于上一轮 breakout 模拟盘持仓），本地四个作用域的挂起命令/执行日志/已处理成交均为 0，未出现未知订单或状态不一致。<b>需注意：</b>①<code>bypass_magic</code> 只按品种×家族派生，不含周期，因此 XAU D1 与 XAU H4 共用 magic 261223，两个状态作用域都把同一笔 XAU 持仓视为自身持仓；在并行挂 D1 与 H4 前应把周期纳入 magic/状态隔离，否则可能重复管理同一仓位。②该存量 XAU 持仓仍带有旧 TP 3384.777，与“关闭固定止盈”版本不一致，仅作为对账观察，不建议长期保留。③今日最新已收盘 K 线为 HOLD，策略未产生新模拟单，策略驱动下单链路已由 7.1 的券商最小闭环覆盖。</div>
  <p><b>每日对账命令（在交易日 H4/D1 收盘后运行）：</b></p>
  <pre class="mono" style="background:#f1f4f6;padding:12px;border-radius:8px;overflow-x:auto">py -3.10 交易运行.py --mode live --symbol BTC --timeframe D1 --family breakout --live-enabled --bypass-acceptance --config reports\\v0.1对照回测\\config_breakout_no_tp.json --cycles 1
py -3.10 交易运行.py --mode live --symbol BTC --timeframe H4 --family breakout --live-enabled --bypass-acceptance --config reports\\v0.1对照回测\\config_breakout_no_tp.json --cycles 1</pre>
</section>

<section id="decision">
  <h2>八、结论与推荐版本</h2>
  <div class="grid g2">
    <div class="kpi good"><div class="label">推荐版本（Paper / DEMO 观察）</div><div class="value">B · breakout 关闭固定止盈</div><div class="note">BTC / ETH 均优于 A 组；参数邻域 18/18 正收益；风险预算与最小手数问题明确</div></div>
    <div class="kpi warn"><div class="label">备选</div><div class="value">C1 · turtle 20/10</div><div class="note">仅 BTC 进攻备选：收益更高但最大回撤约 8.3%、Sharpe 0.52 低于 B 组</div></div>
    <div class="kpi bad"><div class="label">不推荐 / 暂缓</div><div class="value">XAU 全部版本；实盘门禁</div><div class="note">XAU 跨市场盲测失败；全部配置未达统计显著</div></div>
    <div class="kpi"><div class="label">下一步优先级</div><div class="value">3 项</div><div class="note">①解决小资金最小手数约束 ②统一 magic 周期隔离 ③扩大独立样本外与 H4 验证</div></div>
  </div>
  <ol>
    <li><b>采用 B 组作为 v0.1 唯一主候选</b>：<code>family=breakout</code>，<code>breakout_take_profit_mult=None</code>（关闭固定止盈），沿用 20 根唐奇安通道、1.0×ATR 止损、2.0×ATR 入场偏移；仅在 BTC/ETH 的 Paper 与 DEMO 上持续观察。</li>
    <li><b>暂不部署 XAU</b>：独立来源 XAUUSDC 盲测为负收益且回撤扩大；若未来重启 XAU，必须使用 CURATED 来源并重新通过封存研究双门禁。</li>
    <li><b>实盘前处理最小手数</b>：5000 美元账户在 BTC 6 万–12 万美元区间 1% 风险预算不足 0.01 手，出现整段空仓；要么提高账户规模至约 10 万美元量级，要么显式调整风险比例/合约规格并重新回测，不能依赖模拟盘 <code>min_lot_fallback</code> 掩盖。</li>
    <li><b>保持 live 门禁关闭</b>：全部 16 个配置×来源的显著性均未通过（DSR 均低于 0.95 阈值），必须补充更长独立样本与 H4 数据、重新完成封存验收后才考虑实盘。</li>
    <li><b>工程隔离待补</b>：<code>bypass_magic</code> 增加周期维度（或为 D1/H4 分配独立 magic），避免两个周期共同管理同一持仓；同时清理本文对账发现的旧 TP 存量单。</li>
  </ol>
</section>

<section id="git">
  <h2>九、Git 记录、归档清单与交付物</h2>
  <h3>9.1 Git 提交与标签</h3>
  <div class="table-wrap"><table class="compact"><thead><tr><th>提交 / 标签</th><th>说明</th></tr></thead><tbody>
    <tr><td class="mono">7665652</td><td>refactor(layout): 清理一次性文件并规范目录结构（审计修正前基线）</td></tr>
    <tr><td class="mono">f348751<br><span class="pill ok">pre-v0.1-slim</span></td><td>feat: 海龟/突破止盈迁移、审计修正收尾与旧策略归档检查点（76 项文件，已确认无 .secret.key / strategies.yaml / .env / 数据文件入库）</td></tr>
    <tr><td class="mono">94fbfae</td><td>refactor: v0.1 策略层归档瘦身（行情自适应/均值回归/网格及对应测试移入 archive；新增 factory；主干保留 momentum/turtle/breakout）</td></tr>
    <tr><td class="mono">c030fae<br><span class="pill ok">v0.1-slim</span></td><td>fix: 策略家族属性与历史目录索引修正，新增 v0.1 对照回测脚本</td></tr>
    <tr><td class="mono">backup/pre-v0.1-slim</td><td>旧备份标签原指向 833c7cf 的备份分支保留</td></tr>
  </tbody></table></div>
  <h3>9.2 归档清单（只归档不删除）</h3>
  <div class="table-wrap"><table class="compact"><thead><tr><th>归档路径</th><th>原路径</th><th>说明</th></tr></thead><tbody>
    <tr><td class="mono">archive/core/strategy/</td><td class="mono">core/strategy/</td><td>旧 MT5 网格链路（前序检查点已归档）</td></tr>
    <tr><td class="mono">archive/inv/strategy/行情自适应.py</td><td class="mono">inv/strategy/行情自适应.py</td><td>七类行情自适应策略与 W2 因子特征；内部网格导入已指向归档路径</td></tr>
    <tr><td class="mono">archive/inv/strategy/mean_reversion.py</td><td class="mono">inv/strategy/mean_reversion.py</td><td>均值回归策略</td></tr>
    <tr><td class="mono">archive/inv/strategy/grid_planner.py</td><td class="mono">inv/strategy/grid_planner.py</td><td>网格规划与网格生命周期纯函数</td></tr>
    <tr><td class="mono">archive/tests/test_策略因子增强.py</td><td class="mono">tests/test_策略因子增强.py</td><td>32 项归档测试保持 32 passed</td></tr>
  </tbody></table></div>
  <p>完整清单与回退说明见 <code>docs/v0.1策略归档清单.md</code>；备份快照位于工作区 <code>.sessions/38462912504771074/agents/o_000fi4Mc1io/backup_20261231_pre_fix</code>（217 个文件）。</p>
  <h3>9.3 本轮交付物</h3>
  <ul>
    <li><code>reports/v0.1对照回测/inv-quant-trader_v0.1收口交付报告_20261231.html</code>（本报告，单文件自包含）</li>
    <li><code>reports/v0.1对照回测/对照回测结果.json</code>（全部指标、IS/OOS、显著性、权益曲线、邻域矩阵、数据哈希）</li>
    <li><code>scripts/v0.1_对照回测.py</code>（可复现回测脚本）</li>
    <li><code>docs/v0.1策略归档清单.md</code>（归档清单与回退步骤）</li>
    <li><code>reports/v0.1对照回测/config_breakout_no_tp.json</code>（模拟盘临时公开配置，只增加关闭固定止盈参数）</li>
    <li>模拟盘本地状态：<code>运行状态/模拟盘_BTC_D1_breakout</code>、<code>模拟盘_BTC_H4_breakout</code>、<code>模拟盘_XAU_D1_breakout</code>、<code>模拟盘_XAU_H4_breakout</code></li>
  </ul>
  <p class="hint">复现实验命令：<code>py -3.10 scripts/v0.1_对照回测.py</code>；实现哈希 <code>{HASH}…</code> 与回测结果 JSON 一致。</p>
</section>

<footer>inv-quant-trader v0.1 收口报告 · 2026-12-31 · 仅用于研究与模拟盘验证，不构成投资建议</footer>
</div>
<script id="payload" type="application/json">{json.dumps(CHART_PAYLOAD, ensure_ascii=False)}</script>
<script>
const TABLES = {json.dumps(TABLES, ensure_ascii=False)};
const PAYLOAD = JSON.parse(document.getElementById('payload').textContent);
const COLORS = {{breakout_tp2:'#1f6fb2', breakout_no_tp:'#1c7c54', turtle_20_10:'#b8731a', turtle_55_20:'#8d4b8d'}};
let state = {{asset:'BTC', profile:'scaled_100000'}};

function renderTables() {{
  document.getElementById('metricTables').innerHTML = TABLES[state.asset][state.profile];
  renderCurve();
  document.querySelectorAll('#assetTabs .tab-btn').forEach(b => b.classList.toggle('active', b.dataset.asset === state.asset));
  document.querySelectorAll('#profileTabs .tab-btn').forEach(b => b.classList.toggle('active', b.dataset.profile === state.profile));
}}

function fmtDate(t) {{
  const d = new Date(t * 1000);
  return d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0');
}}

function renderCurve() {{
  const conf = PAYLOAD[state.asset];
  const series = conf.profiles[state.profile];
  const W = 980, H = 340, pad = {{l: 58, r: 18, t: 16, b: 34}};
  const seriesData = series.map(s => ({{
    key: s.key, label: s.label, color: COLORS[s.key],
    pts: s.curve.map(p => ({{t: p.t, y: (p.v / s.initial - 1) * 100}}))
  }})).filter(s => s.pts.length > 1);
  if (!seriesData.length) {{ document.getElementById('curveChart').innerHTML = '<p class="hint">无权益曲线数据</p>'; return; }}
  const allT = seriesData.flatMap(s => s.pts.map(p => p.t));
  const allY = seriesData.flatMap(s => s.pts.map(p => p.y));
  const minT = Math.min(...allT), maxT = Math.max(...allT);
  let minY = Math.min(...allY, 0), maxY = Math.max(...allY, 0);
  const padY = (maxY - minY || 1) * 0.08; minY -= padY; maxY += padY;
  const X = t => pad.l + (t - minT) / (maxT - minT || 1) * (W - pad.l - pad.r);
  const Y = y => pad.t + (maxY - y) / (maxY - minY || 1) * (H - pad.t - pad.b);
  let svg = `<svg viewBox="0 0 ${{W}} ${{H}}" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="权益曲线">`;
  const ticks = 4;
  for (let i = 0; i <= ticks; i++) {{
    const y = minY + (maxY - minY) * i / ticks;
    svg += `<line x1="${{pad.l}}" x2="${{W - pad.r}}" y1="${{Y(y)}}" y2="${{Y(y)}}" stroke="#e3e8eb" stroke-width="1"/>`;
    svg += `<text x="${{pad.l - 8}}" y="${{Y(y) + 4}}" text-anchor="end" font-size="11" fill="#5b6b78">${{y.toFixed(1)}}%</text>`;
  }}
  const zero = Y(0);
  svg += `<line x1="${{pad.l}}" x2="${{W - pad.r}}" y1="${{zero}}" y2="${{zero}}" stroke="#9fb0bb" stroke-dasharray="4 4"/>`;
  for (let i = 0; i <= 5; i++) {{
    const t = minT + (maxT - minT) * i / 5;
    svg += `<text x="${{X(t)}}" y="${{H - 10}}" text-anchor="middle" font-size="11" fill="#5b6b78">${{fmtDate(t)}}</text>`;
  }}
  seriesData.forEach(s => {{
    const d = s.pts.map((p, i) => (i ? 'L' : 'M') + X(p.t).toFixed(1) + ',' + Y(p.y).toFixed(1)).join(' ');
    svg += `<path d="${{d}}" fill="none" stroke="${{s.color}}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
  }});
  svg += '</svg>';
  document.getElementById('curveChart').innerHTML = svg;
  const title = `${{conf.label}} · ${{state.profile === 'scaled_100000' ? '放大口径 100,000' : '标准口径 5,000'}} 权益曲线`;
  document.getElementById('curveTitle').textContent = title;
  document.getElementById('curveLegend').innerHTML = seriesData.map(s => `<span><i style="background:${{s.color}}"></i>${{s.label}}</span>`).join('');
}}

document.querySelectorAll('#assetTabs .tab-btn').forEach(b => b.addEventListener('click', () => {{ state.asset = b.dataset.asset; renderTables(); }}));
document.querySelectorAll('#profileTabs .tab-btn').forEach(b => b.addEventListener('click', () => {{ state.profile = b.dataset.profile; renderTables(); }}));
renderTables();
</script>
</body>
</html>
"""

target = OUT / "inv-quant-trader_v0.1收口交付报告_20261231.html"
target.write_text(HTML, encoding="utf-8")
print("written", target, len(HTML), "chars")
