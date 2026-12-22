"""环境自检：依赖、行情目录、运行配置与封存验收状态。

用法：
    python -m inv doctor
"""
from __future__ import annotations

import importlib.util
import json
import platform
import sys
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
    for asset in ("BTC", "ETH", "XAU"):
        row = acceptance.get(asset) if isinstance(acceptance, dict) else None
        if not isinstance(row, dict):
            checks.append(("WARN", f"封存验收 {asset}", "结论中缺少该资产"))
            continue
        passed = bool(row.get("economic_pass") and row.get("provenance_pass"))
        hash_match = row.get("implementation_hash") == current_hash
        if passed and hash_match and row.get("enabled"):
            state = "已通过且启用"
        elif passed and hash_match:
            state = "已通过但未启用"
        elif not hash_match:
            state = "实现哈希与结论不一致，需重新完成开发段与封存验收"
        else:
            state = "未通过，保持 Paper"
        level = "PASS" if (passed and hash_match) else "WARN"
        checks.append((level, f"封存验收 {asset}", state))
    return checks


def run_checks() -> list[tuple[str, str, str]]:
    """返回 [(级别, 检查项, 说明)]，级别为 PASS / WARN / FAIL。"""
    root = project_root()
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
                checks.append(("PASS", "运行配置", str(config_path)))
        except (OSError, ValueError) as exc:
            checks.append(("FAIL", "运行配置", f"无法解析：{exc}"))
    else:
        checks.append(("FAIL", "运行配置", f"缺少 {config_path}"))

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