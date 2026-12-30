"""环境自检：依赖、行情目录、运行配置与封存验收状态。

用法：
    python -m inv doctor
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import sys
import time
from pathlib import Path

from inv.paths import HISTORY_ENV_VAR, default_history_dir, project_root

# (模块名, 是否必需, 用途说明)
_DEPENDENCIES = (
    ("numpy", True, "数值计算"),
    ("pandas", True, "行情特征计算"),
    ("yaml", True, "旧版策略配置解析"),
    ("pyarrow", True, "Parquet 历史行情读取"),
    ("MetaTrader5", False, "纸面/实盘 MT5 接入（仅 Windows 可用）"),
    ("cryptography", False, "旧版实盘链路加密"),
    ("dotenv", False, "旧版实盘链路环境变量加载"),
)


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _configured_symbols(root: Path) -> list[str]:
    """读取运行配置的品种列表（运行品种唯一事实来源）。"""
    try:
        config = json.loads((root / "config" / "公开运行配置.json").read_text(encoding="utf-8"))
        symbols = config.get("symbols") if isinstance(config, dict) else None
        if isinstance(symbols, dict):
            return [str(name) for name in symbols]
    except (OSError, ValueError):
        pass
    return []


def _acceptance_checks(root: Path) -> list[tuple[str, str, str]]:
    """检查封存验收结论与当前源码的 implementation_hash 是否一致。"""
    acceptance_path = root / "reports" / "改造验证" / "策略验收结论.json"
    if not acceptance_path.is_file():
        return [("WARN", "封存验收", "未找到 reports/改造验证/策略验收结论.json，Live 模式不可用")]
    try:
        acceptance = json.loads(acceptance_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [("FAIL", "封存验收", f"无法解析：{exc}")]

    try:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        import 策略研究

        current_hash = 策略研究.implementation_hash()
    except Exception as exc:  # 自检需要给出可读原因，不向上抛出
        return [("FAIL", "实现哈希", f"无法计算 implementation_hash：{exc}")]

    checks: list[tuple[str, str, str]] = []
    configured = _configured_symbols(root)
    acceptance_keys = list(acceptance.keys()) if isinstance(acceptance, dict) else []
    # 先检查运行配置内的品种，再列出已移出运行品种的历史封存记录（如 ETH）。
    assets = configured + [asset for asset in acceptance_keys if asset not in configured]
    for asset in assets:
        row = acceptance.get(asset) if isinstance(acceptance, dict) else None
        if asset not in configured:
            checks.append(("WARN", f"封存验收 {asset}", "已移出运行品种（仅保留历史研究数据与封存记录）"))
            continue
        if not isinstance(row, dict):
            checks.append(("WARN", f"封存验收 {asset}", "结论中缺少该资产"))
            continue
        passed = bool(row.get("economic_pass") and row.get("provenance_pass"))
        hash_match = row.get("implementation_hash") == current_hash
        if passed and hash_match and row.get("enabled"):
            state = "已通过且启用"
        elif passed and hash_match:
            state = "已通过但未启用，账号验证待完成"
        elif not hash_match:
            state = "实现哈希与结论不一致，需重新完成开发段与封存验收"
        else:
            state = "未通过，保持 Paper"
        level = "PASS" if (passed and hash_match) else "WARN"
        checks.append((level, f"封存验收 {asset}", state))
    return checks


def _mt5_env_check() -> tuple[str, str, str]:
    """只报告环境变量是否已设置，绝不输出值。"""
    names = ("MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER")
    set_count = sum(1 for name in names if os.environ.get(name))
    if set_count == len(names):
        return "PASS", "MT5 环境变量", "已设置（值不显示）"
    return "WARN", "MT5 环境变量", "未设置；离线纸面/研究模式可继续，实盘启动前需配置"


def _runtime_json_checks(root: Path) -> list[tuple[str, str, str]]:
    """只读检查运行状态 JSON 的可解析性和未知订单，不读取日志、CSV 或数据库。"""
    checks: list[tuple[str, str, str]] = []
    runtime_dir = root / "运行状态"
    if not runtime_dir.is_dir():
        checks.append(("WARN", "运行状态目录", "尚未生成；首次实盘/监控运行后会自动创建"))
        return checks

    json_files = [
        path for path in runtime_dir.rglob("*.json")
        if path.is_file() and not path.name.endswith(".writing")
    ]
    invalid: list[str] = []
    unknown_commands = 0
    for path in json_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            invalid.append(str(path.relative_to(root)))
            continue
        if isinstance(data, dict):
            pending = data.get("pending_commands")
            if isinstance(pending, dict):
                unknown_commands += sum(
                    1 for row in pending.values()
                    if isinstance(row, dict) and row.get("status") == "unknown"
                )

    if invalid:
        checks.append(("WARN", "运行状态 JSON", f"{len(invalid)} 个状态文件无法解析；启动前需人工核对：{', '.join(invalid[:3])}"))
    else:
        checks.append(("PASS", "运行状态 JSON", f"已检查 {len(json_files)} 个状态文件，均可解析"))

    if unknown_commands:
        checks.append(("WARN", "未知待对账订单", f"发现 {unknown_commands} 个 unknown 命令；实盘会阻止新增订单，等待券商历史对账"))
    else:
        checks.append(("PASS", "未知待对账订单", "未发现 unknown 命令"))
    return checks


def _heartbeat_check(root: Path, stale_seconds: float = 120.0) -> tuple[str, str, str]:
    heartbeat_path = root / "运行状态" / "常驻监控" / "心跳.json"
    if not heartbeat_path.is_file():
        return "WARN", "常驻监控心跳", "未发现心跳文件；监控未运行或尚未完成首轮"
    try:
        heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
        timestamp = float(heartbeat.get("timestamp", 0) or 0)
        if timestamp <= 0:
            raise ValueError("缺少 timestamp")
        age = time.time() - timestamp
        if age > stale_seconds:
            return "WARN", "常驻监控心跳", f"心跳已过期 {age:.0f} 秒（阈值 {stale_seconds:.0f} 秒），请检查监控进程"
        return "PASS", "常驻监控心跳", f"心跳正常（{age:.0f} 秒前更新）"
    except (OSError, ValueError, TypeError):
        return "WARN", "常驻监控心跳", "心跳文件无法解析或时间戳无效"


def _alert_channel_check() -> tuple[str, str, str]:
    webhook_configured = bool(os.environ.get("INV_ALERT_WEBHOOK") or os.environ.get("INV_FEISHU_WEBHOOK"))
    if webhook_configured:
        return "PASS", "告警通道", "已配置 Webhook；本地 JSONL 渠道始终可用（不显示 URL）"
    return "WARN", "告警通道", "未配置 Webhook，当前仅使用本地 JSONL 与标准输出"


def run_checks(root: Path | None = None) -> list[tuple[str, str, str]]:
    """返回 [(级别, 检查项, 说明)]，级别为 PASS / WARN / FAIL。"""
    root = Path(root) if root is not None else project_root()
    checks: list[tuple[str, str, str]] = []
    py_ok = sys.version_info >= (3, 10)
    checks.append(("PASS" if py_ok else "FAIL", "Python 版本",
                   f"{platform.python_version()}（需要 >= 3.10）"))

    for module, required, purpose in _DEPENDENCIES:
        if _has_module(module):
            checks.append(("PASS", f"依赖 {module}", purpose))
        else:
            checks.append(("FAIL" if required else "WARN", f"依赖 {module}",
                           f"未安装（{purpose}）"))

    config_path = root / "config" / "公开运行配置.json"
    if config_path.is_file():
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
            missing = sorted({"magic", "symbols", "parameters", "risk"} - set(config))
            if missing:
                checks.append(("FAIL", "运行配置", f"缺少字段：{', '.join(missing)}"))
            else:
                # 校验运行品种与组合权重配置（与 交易运行.py 的口径保持一致）。
                symbols = config.get("symbols")
                magic = config.get("magic")
                weights = config.get("portfolio_weights")
                if not isinstance(symbols, dict) or not symbols:
                    raise ValueError("symbols 必须为非空映射")
                if isinstance(magic, bool) or not isinstance(magic, int) or magic <= 0:
                    raise ValueError("magic 必须为正整数")
                if weights is not None:
                    if not isinstance(weights, dict):
                        raise ValueError("portfolio_weights 必须为映射")
                    extra = sorted(set(weights) - set(symbols))
                    if extra:
                        raise ValueError(f"portfolio_weights 含未配置品种：{', '.join(extra)}")
                    for asset in symbols:
                        if asset not in weights:
                            raise ValueError(f"portfolio_weights 缺少品种权重：{asset}")
                        value = weights[asset]
                        if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 <= value <= 1):
                            raise ValueError(f"品种 {asset} 的组合权重必须在 [0,1] 内")
                    total = sum(weights.values())
                    if total <= 0 or total > 1 + 1e-9:
                        raise ValueError("portfolio_weights 权重之和必须在 (0,1] 内")
                checks.append(("PASS", "运行配置", f"{config_path}（运行品种：{'、'.join(symbols)}）"))
        except (OSError, ValueError) as exc:
            checks.append(("FAIL", "运行配置", f"无法解析：{exc}"))
    else:
        checks.append(("FAIL", "运行配置", f"缺少 {config_path}"))

    checks.append(_mt5_env_check())
    checks.extend(_runtime_json_checks(root))
    checks.append(_heartbeat_check(root))
    checks.append(_alert_channel_check())

    history = Path(default_history_dir())
    if history.is_dir():
        checks.append(("PASS", "历史行情目录",
                       f"{history}（可用 --history 或环境变量 {HISTORY_ENV_VAR} 覆盖）"))
    else:
        checks.append(("WARN", "历史行情目录",
                       f"未找到 {history}（纸面/回测/研究前请准备行情或设置 {HISTORY_ENV_VAR}）"))

    checks.extend(_acceptance_checks(root))
    return checks


def main() -> int:
    checks = run_checks()
    for level, item, detail in checks:
        print(f"[{level}] {item}: {detail}")
    failures = sum(1 for level, _, _ in checks if level == "FAIL")
    warnings = sum(1 for level, _, _ in checks if level == "WARN")
    print(f"自检完成：{len(checks)} 项，FAIL {failures}，WARN {warnings}")
    return 0 if failures == 0 else 1