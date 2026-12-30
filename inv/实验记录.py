"""研究运行清单（run manifest）与追加式运行索引。

每次 develop/finalize 运行生成一份 JSON 清单，记录运行身份、代码版本、
参数、数据集哈希与质量标记等可复现信息；同时以 JSONL 追加方式维护
``运行索引.jsonl``，只追加、不覆盖历史记录。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

# 数据集元数据中允许写入清单的字段，避免把基准结果等大对象塞进清单。
_DATASET_FIELDS = (
    "sha256", "version", "rows", "quality_status", "quality_flags",
    "curated", "quality_gate", "quality_blockers", "source",
)
INDEX_FILENAME = "运行索引.jsonl"


def _project_root() -> Path:
    """返回项目根目录（本文件位于 inv/ 下）。"""
    return Path(__file__).resolve().parents[1]


def _git_commit() -> str:
    """尝试读取当前 HEAD 短提交号；非 git 环境或失败时返回“未记录”，绝不抛错。"""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(_project_root()),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        commit = (completed.stdout or "").strip()
        return commit if commit else "未记录"
    except (OSError, subprocess.SubprocessError):
        return "未记录"


def _file_sha256(path: Path) -> str:
    """计算文件 sha256；读取失败时返回“未记录”，不阻断清单生成。"""
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return "未记录"


def normalize_datasets(data_datasets: Any) -> dict[str, dict[str, Any]]:
    """把研究侧的数据集结构归一化为清单字段。

    支持：
    - ``{逻辑键: 元数据 dict}``：仅提取白名单字段；若含 path 且缺少 sha256，
      尝试现场计算文件哈希；
    - ``{逻辑键: 路径字符串/Path}``：计算哈希并记录路径；
    - 列表形式的数据集条目（每项为 dict 或路径）。

    任何单个数据集处理失败都降级为“未记录”，不影响整体清单生成。
    """
    normalized: dict[str, dict[str, Any]] = {}

    def _normalize_one(key: str, value: Any) -> None:
        entry: dict[str, Any] = {}
        if isinstance(value, Mapping):
            for field in _DATASET_FIELDS:
                if field in value:
                    entry[field] = value[field]
            path_value = value.get("path")
            if path_value and "sha256" not in entry:
                path = Path(str(path_value))
                if path.is_file():
                    entry["sha256"] = _file_sha256(path)
                else:
                    entry["sha256"] = "未记录"
        elif isinstance(value, (str, Path)):
            path = Path(str(value))
            entry = {
                "path": str(path),
                "sha256": _file_sha256(path) if path.is_file() else "未记录",
            }
        else:
            entry = {"raw": str(value)[:200]}

        # 统一保证关键字段存在，缺失写“未记录”/空列表。
        entry.setdefault("sha256", "未记录")
        entry.setdefault("version", "未记录")
        entry.setdefault("rows", 0)
        entry.setdefault("quality_status", [])
        entry.setdefault("quality_flags", [])
        entry.setdefault("curated", None)
        entry.setdefault("quality_gate", "未记录")
        entry.setdefault("quality_blockers", [])
        normalized[str(key)] = entry

    if isinstance(data_datasets, Mapping):
        for key, value in data_datasets.items():
            _normalize_one(str(key), value)
    elif isinstance(data_datasets, Sequence) and not isinstance(data_datasets, (str, bytes)):
        for index, value in enumerate(data_datasets):
            if isinstance(value, Mapping) and "dataset" in value:
                key = str(value.get("dataset"))
            else:
                key = f"dataset_{index}"
            _normalize_one(key, value)
    return normalized


def build_run_manifest(
    phase: str,
    *,
    params: Mapping[str, Any] | None = None,
    data_datasets: Any = None,
    seed: int = 42,
    implementation_hash: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构建一份可复现运行清单（纯数据字典，可直接 JSON 序列化）。

    参数:
        phase: 运行阶段，如 development / sealed_acceptance。
        params: 本次运行的命令行与策略参数。
        data_datasets: 数据集元数据（dict 或列表），自动提取哈希/版本/行数/质量标记。
        seed: 随机种子。
        implementation_hash: 代码实现哈希；为空时尝试惰性导入研究模块计算，
            仍失败则写“未记录”。
        extra: 额外字段（如 source_override、protocol_hash 等），合并到 extra 节点。
    """
    created_at = datetime.now(timezone.utc).isoformat()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{timestamp}-{secrets.token_hex(4)}"

    code_hash = implementation_hash
    if not code_hash:
        try:
            # 惰性导入，避免与 策略研究.py 形成循环导入。
            from 策略研究 import implementation_hash as _compute_hash

            code_hash = _compute_hash()
        except Exception:  # noqa: BLE001 - 清单生成不得因哈希计算失败而中断
            code_hash = "未记录"

    manifest: dict[str, Any] = {
        "run_id": run_id,
        "created_at": created_at,
        "phase": str(phase),
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "git_commit": _git_commit(),
        "implementation_hash": code_hash or "未记录",
        "seed": int(seed),
        "params": dict(params or {}),
        "datasets": normalize_datasets(data_datasets),
        "extra": dict(extra or {}),
    }
    return manifest


def manifest_sidecar_name(output_name: str | Path) -> str:
    """根据主输出文件名生成同名清单文件名：``开发研究.json`` -> ``开发研究.manifest.json``。"""
    name = Path(output_name).name
    if name.endswith(".json"):
        return name[:-5] + ".manifest.json"
    return name + ".manifest.json"


def write_manifest(directory: str | Path, name: str, manifest: Mapping[str, Any]) -> Path:
    """原子写入 JSON 清单（先写临时文件再替换），返回最终路径。"""
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / name
    temporary = target.with_name(target.name + ".tmp")
    payload = json.dumps(dict(manifest), ensure_ascii=False, indent=2, sort_keys=False)
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    os.replace(temporary, target)
    return target


def append_run_index(directory: str | Path, manifest: Mapping[str, Any]) -> Path:
    """把清单以单行 JSON 追加到 ``运行索引.jsonl``；只追加，不修改历史行。"""
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    index_path = target_dir / INDEX_FILENAME
    line = json.dumps(dict(manifest), ensure_ascii=False, sort_keys=False)
    with index_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
    return index_path


__all__ = [
    "build_run_manifest",
    "write_manifest",
    "append_run_index",
    "normalize_datasets",
    "manifest_sidecar_name",
    "INDEX_FILENAME",
]
