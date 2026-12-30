"""inv-quant-trader 统一命令行入口。

用法：
    python -m inv trade [交易运行参数...]     交易入口：paper（默认）/ backtest / live
    python -m inv research [策略研究参数...]  封存研究入口：development（默认）/ finalize
    python -m inv legacy [run.py 参数...]    旧版 MT5 网格执行器（archive 链路，非 v0.1 主干）
    python -m inv doctor                      环境自检
    python -m inv version                     显示版本

可编辑安装（pip install -e .）后也可以直接使用 ``inv-quant`` 命令，参数与 ``python -m inv`` 相同。
各子命令参数与对应根目录脚本完全一致，例如：
    python -m inv trade --mode paper --symbol BTC --timeframe D1 --family regime_adaptive
"""
from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

from inv import __version__

# 子命令 -> 帮助说明（顺序即帮助文档中的顺序）
_COMMANDS = {
    "trade": "交易入口（paper/backtest/live），等价于 python 交易运行.py",
    "research": "策略研究入口（development/finalize），等价于 python 策略研究.py",
    "legacy": "旧版 MT5 网格执行器（archive 链路，非 v0.1 主干），对应 run.legacy_main",
    "doctor": "环境自检：依赖、行情目录、运行配置与封存验收状态",
    "version": "显示版本号",
}


def _repo_root() -> Path:
    """源码目录（或可编辑安装）下的仓库根目录。"""
    return Path(__file__).resolve().parents[1]


def _load_root_script(stem: str):
    """加载位于仓库根目录的脚本模块（交易运行.py / 策略研究.py / run.py）。"""
    root = _repo_root()
    if not (root / f"{stem}.py").is_file():
        raise SystemExit(
            f"未在 {root} 找到 {stem}.py；请从源码目录运行，或先执行 pip install -e . 以可编辑方式安装"
        )
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return importlib.import_module(stem)


def _dispatch(command: str, rest: list[str]) -> int:
    if command == "trade":
        module = _load_root_script("交易运行")
        saved = sys.argv
        sys.argv = [f"python -m inv {command}", *rest]
        try:
            return int(module.main(rest) or 0)
        finally:
            sys.argv = saved
    if command == "research":
        module = _load_root_script("策略研究")
        # 策略研究.main() 直接读取 sys.argv，这里临时替换后调用，保持其源码不变。
        saved = sys.argv
        sys.argv = [f"python -m inv {command}", *rest]
        try:
            module.main()
        finally:
            sys.argv = saved
        return 0
    if command == "legacy":
        module = _load_root_script("run")
        saved = sys.argv
        sys.argv = [f"python -m inv {command}", *rest]
        try:
            return int(module.legacy_main(rest) or 0)
        finally:
            sys.argv = saved
    if command == "doctor":
        if rest:
            print("doctor 不接受额外参数", file=sys.stderr)
            return 2
        from inv.doctor import main as doctor_main

        return doctor_main()
    if command == "version":
        print(f"inv-quant-trader {__version__}")
        return 0
    raise SystemExit(f"未知子命令：{command}")


def _safe_console() -> None:
    """在非中文代码页的控制台上避免中文帮助信息触发编码错误。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


def main(argv=None) -> int:
    _safe_console()
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="inv-quant",
        description="inv-quant-trader 统一命令行入口（BTC/XAU 量化交易系统，MT5，运行品种以公开运行配置为准）",
        epilog="例如：python -m inv trade --mode paper --symbol BTC --timeframe D1",
    )
    parser.add_argument("-V", "--version", action="version",
                        version=f"inv-quant-trader {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    for name, help_text in _COMMANDS.items():
        # add_help=False：子命令参数原样透传给对应脚本，--help 由脚本自己打印
        sub.add_parser(name, help=help_text, add_help=False)
    if not argv:
        parser.print_help()
        return 2
    namespace, rest = parser.parse_known_args(argv)
    if not namespace.command:
        parser.print_help()
        return 2
    return _dispatch(namespace.command, rest)