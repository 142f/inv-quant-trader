"""回测结果报告生成器。"""

from __future__ import annotations

from statistics import fmean
from typing import Sequence

from inv.domain.models import BacktestResult, Trade
from inv.backtest.metrics import metrics_summary


class BacktestReporter:
    """回测报告生成器。"""

    @staticmethod
    def text_report(
        result: BacktestResult,
        strategy_name: str = "未知策略",
        detailed: bool = True,
    ) -> str:
        """生成文本格式的回测报告。"""
        m = result.metrics
        lines = [
            f"===== {strategy_name} 回测报告 =====",
            "",
            "--- 绩效指标 ---",
            metrics_summary(m),
        ]

        if detailed:
            lines.extend([
                "",
                "--- 回撤与连亏 ---",
                f"  最长回撤持续周期: {m.max_drawdown_duration} 个K线周期",
                f"  最大连续亏损笔数: {m.max_consecutive_losses} 笔",
            ])
            if result.trades:
                lines.extend([
                    "",
                    "--- 交易统计 ---",
                    BacktestReporter._trade_stats(result.trades),
                ])
            if result.diagnostics:
                lines.extend([
                    "",
                    "--- 诊断信息 ---",
                    *[f"  {k}: {v:.4f}" if isinstance(v, float) else f"  {k}: {v}"
                      for k, v in result.diagnostics.items()],
                ])

        lines.append("=" * 40)
        return "\n".join(lines)

    @staticmethod
    def compare_reports(
        results: dict[str, BacktestResult],
    ) -> str:
        """对比多个策略的回测结果。"""
        if not results:
            return "无结果可比较"

        header = f"{'策略':<20} {'收益':>10} {'夏普':>6} {'回撤':>7} {'胜率':>6} {'交易':>5}"
        sep = "-" * len(header)
        lines = ["多策略对比:", sep, header, sep]

        for name, result in sorted(
            results.items(),
            key=lambda item: item[1].metrics.sharpe_ratio,
            reverse=True,
        ):
            m = result.metrics
            lines.append(
                f"{name:<20} {m.net_profit:>10.2f} {m.sharpe_ratio:>6.2f} "
                f"{m.max_drawdown:>6.2%} {m.win_rate:>5.1%} {m.trade_count:>5}"
            )
        lines.extend([sep, f"总计: {len(results)} 个策略"])
        return "\n".join(lines)

    @staticmethod
    def _trade_stats(trades: Sequence[Trade]) -> str:
        """生成交易统计信息。"""
        if not trades:
            return "无交易记录"

        pnls = [t.net_pnl for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]

        avg_win = fmean(wins) if wins else 0.0
        avg_loss = fmean(losses) if losses else 0.0
        max_win = max(wins) if wins else 0.0
        max_loss = min(losses) if losses else 0.0
        # entry_time/exit_time 为 Unix 秒级时间戳（或 datetime），差值是实际持仓秒数，
        # 不是 K 线根数；按时间单位换算展示。
        holding_seconds = [BacktestReporter._holding_seconds(t) for t in trades]
        avg_holding_seconds = fmean(holding_seconds) if holding_seconds else 0.0
        max_consecutive_losses = BacktestReporter._max_consecutive_losses(pnls)

        return (
            f"总交易次数: {len(trades)}\n"
            f"盈利交易: {len(wins)} ({len(wins)/len(trades)*100:.1f}%)\n"
            f"亏损交易: {len(losses)} ({len(losses)/len(trades)*100:.1f}%)\n"
            f"平均盈利: {avg_win:.2f}  |  最大盈利: {max_win:.2f}\n"
            f"平均亏损: {avg_loss:.2f}  |  最大亏损: {max_loss:.2f}\n"
            f"平均持仓时长: {BacktestReporter._format_duration(avg_holding_seconds)}\n"
            f"最大连续亏损: {max_consecutive_losses} 笔"
        )

    @staticmethod
    def _holding_seconds(trade) -> float:
        """将一笔交易的平仓/开仓时间差统一换算为秒；兼容 datetime 与时间戳。"""
        delta = trade.exit_time - trade.entry_time
        total_seconds = getattr(delta, "total_seconds", None)
        if callable(total_seconds):
            return float(total_seconds())
        return float(delta)

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """按时间单位自适应展示持仓时长：不足 1 小时显示秒，否则显示小时并附秒数。"""
        seconds = max(0.0, float(seconds))
        if seconds < 3600.0:
            return f"{seconds:.1f} 秒"
        hours = seconds / 3600.0
        return f"{hours:.2f} 小时（约 {seconds:.0f} 秒）"

    @staticmethod
    def _max_consecutive_losses(pnls: Sequence[float]) -> int:
        """统计最大连续亏损笔数（净盈亏严格小于 0）。"""
        current = 0
        longest = 0
        for pnl in pnls:
            if pnl < 0:
                current += 1
                longest = max(longest, current)
            else:
                current = 0
        return longest


__all__ = ["BacktestReporter"]