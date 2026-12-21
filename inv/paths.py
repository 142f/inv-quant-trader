"""路径解析工具：工程根目录与历史行情目录默认值。

历史行情目录解析优先级：
1. 环境变量 ``INV_HISTORY_DIR``；
2. 同级仓库 ``../inv-trend-platform/data``（行情平台现名，源码目录或可编辑安装下可用）；
3. 同级旧目录名 ``../inv-trend-trading/data``（更名前的仓库名，保留兼容）；
4. 兼容旧默认值 ``E:\\Project\\inv-trend-trading\\data``。
"""
from __future__ import annotations

import os
from pathlib import Path

HISTORY_ENV_VAR = "INV_HISTORY_DIR"
_SIBLING_REPO_NAMES = ("inv-trend-platform", "inv-trend-trading")
_LEGACY_HISTORY_DIR = r"E:\Project\inv-trend-trading\data"


def project_root() -> Path:
    """返回仓库根目录（inv 包的上一级目录）。"""
    return Path(__file__).resolve().parents[1]


def default_history_dir() -> str:
    """返回默认历史行情目录；不检查最终回退目录是否存在。"""
    override = os.environ.get(HISTORY_ENV_VAR, "").strip()
    if override:
        return override
    parent = project_root().parent
    for repo_name in _SIBLING_REPO_NAMES:
        sibling = parent / repo_name / "data"
        if sibling.is_dir():
            return str(sibling)
    return _LEGACY_HISTORY_DIR