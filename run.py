"""量化系统主执行入口：环境初始化、参数解析与守护进程启动。"""

import argparse
import os
import sys
import traceback

def _env_numeric(env_name: str, caster, default):
    raw = os.environ.get(env_name)
    if raw is None:
        return default
    raw = str(raw).strip()
    if raw == "":
        return default
    try:
        return caster(raw)
    except (TypeError, ValueError):
        from core.logger import Logger
        Logger.log("系统", "警告", f"环境变量 {env_name}={raw!r} 非法，已回退默认值 {default}")
        return default


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="网格交易执行器 (有界循环，无死循环)")
    
    parser.add_argument(
        "--cycles",
        type=int,
        default=_env_numeric("INV_CYCLES", int, 999999999),
        help="最大循环执行次数 (默认: 999999999)",
    )
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=_env_numeric("INV_MAX_SECONDS", float, 0.0),
        help="最大运行时间限制(秒)，超时自动退出，0 表示不限制",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=_env_numeric("INV_INTERVAL", float, 1.0),
        help="每次循环间的休眠间隔(秒) (默认: 1.0)",
    )
    return parser.parse_args(argv)


def legacy_main(argv=None):
    """保留旧接口供显式兼容调用；默认入口使用无账户纸面运行。"""
    # 旧 core 链路已冻结维护：仅修复安全缺陷、不新增功能；新功能请使用统一入口。
    # 弃用提示输出到 stderr，避免污染 stdout 上的 JSON/脚本解析结果。
    print(
        "【弃用提示】python -m inv legacy 对应旧 core 网格链路，现已冻结维护，"
        "仅修复安全缺陷、不新增功能；新功能请使用 python -m inv trade/research。"
        "退役边界见 docs/旧链路退役边界.md。",
        file=sys.stderr,
        flush=True,
    )
    from core.logger import Logger
    from core.broker import MT5Broker
    from core.infra import ConfigRepository
    from archive.core.strategy.manager import StrategyManager
    from core.runtime import Runner
    args = parse_args(argv)

    broker = MT5Broker()
    if not broker.initialize():
        Logger.log("系统", "致命错误", "MT5 终端初始化失败，请检查终端连接状态或授权")
        return 1

    try:
        config_loader = ConfigRepository()
        strategy_manager = StrategyManager(broker, config_loader)
        runner = Runner(broker, strategy_manager)

        Logger.log(
            "系统",
            "系统启动",
            f"系统已就绪 (cycles={args.cycles}, max_seconds={args.max_seconds}, interval={args.interval})"
        )

        runner.run(**vars(args))

    except KeyboardInterrupt:
        Logger.log("系统", "系统停止", "接收到操作系统的中断信号 (Ctrl+C)，正在安全退出...")
    except Exception as exc:
        error_trace = traceback.format_exc()
        Logger.log("系统", "运行崩溃", f"主循环发生未捕获的严重异常: {exc}\n{error_trace}")
        return 1
    finally:
        broker.shutdown()
        Logger.log("系统", "系统停止", "底层终端连接已断开，资源释放完毕")

    return 0


def main(argv=None):
    from 交易运行 import main as unified_main
    return unified_main(argv)


if __name__ == "__main__":
    sys.exit(main())
