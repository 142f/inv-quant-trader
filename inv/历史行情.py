"""仅从明确授权的行情目录读取行情目录索引与 Parquet，不读取交易运行记录。"""
import hashlib
import sqlite3
import sys
from pathlib import Path

# 明确禁止用于正式研究/验收的数据质量标记。
BLOCKING_QUALITY_FLAGS = ("LEGACY_ONLY", "RAW_SOURCE_UNAVAILABLE")
# 正式门禁要求质量状态中包含 CURATED。
CURATED_STATUS = "CURATED"


def evaluate_quality_gate(quality_status, quality_flags) -> tuple[bool, list[str]]:
    """评估单个数据集是否通过严格质量门禁。

    参数:
        quality_status: 质量状态列表（可能含多个状态）
        quality_flags: 质量标记列表

    返回:
        (curated, blockers)：curated 为 True 表示通过；blockers 为中文原因列表。
    """
    statuses = {str(item).strip() for item in (quality_status or []) if str(item).strip()}
    flags = {str(item).strip() for item in (quality_flags or []) if str(item).strip()}
    blockers: list[str] = []
    for blocking_flag in BLOCKING_QUALITY_FLAGS:
        if blocking_flag in flags:
            blockers.append(f"含禁止性质量标记 {blocking_flag}")
    if CURATED_STATUS not in statuses:
        blockers.append(
            "quality_status 不含 CURATED（实际状态："
            + ("、".join(sorted(statuses)) if statuses else "缺失")
            + "）"
        )
    return (not blockers), blockers


def load_history(root, *, require_curated: bool = True):
    """从授权行情目录加载全部品种/周期的 K 线。

    参数:
        root: 行情根目录
        require_curated: 默认 True。当任一数据集带 LEGACY_ONLY /
            RAW_SOURCE_UNAVAILABLE 标记，或 quality_status 不含 CURATED 时，
            抛出中文 ValueError 并列出资产、周期与原因。
            显式传入 False 时仅用于已标注的探索性分析，元数据会写入
            quality_gate='exploratory_override'、curated=False。

    返回:
        {(资产, 周期): (K 线列表, 元数据字典)}
    """
    import pandas as pd
    from inv.domain.models import Bar
    root = Path(root).resolve()
    local_dependencies = Path(__file__).resolve().parents[1] / '依赖'
    if local_dependencies.is_dir():
        sys.path.insert(0, str(local_dependencies))
    # 优先使用权威索引 研究目录_v3.sqlite3；metadata 下可能同时存在迁移备份库，
    # 不能把备份库当作候选索引（否则误报索引不唯一）。
    all_databases = list((root / 'metadata').glob('*.sqlite3'))
    databases = [p for p in all_databases if p.name == '研究目录_v3.sqlite3']
    if not databases:
        databases = all_databases
    if len(databases) != 1:
        raise ValueError('历史行情目录索引不唯一或不存在')
    # mode=ro，禁止更新外部数据或其索引。
    connection = sqlite3.connect(databases[0].as_uri() + '?mode=ro', uri=True)
    query = '''SELECT h.symbol,h.timeframe,o.path,o.stored_sha256,v.version
        FROM dataset_heads h JOIN dataset_versions v ON v.version=h.version
        JOIN data_aliases a ON a.logical_path=v.artifact_path
        JOIN data_objects o ON o.object_id=a.object_id
        WHERE (h.symbol IN ('BTC','ETH') AND h.channel='curated' AND h.timeframe='D1')
        OR (h.symbol IN ('BTCUSDT_BINANCE','ETHUSDT_BINANCE') AND h.timeframe='H4')
        OR (h.symbol='XAUUSD_DUKAS' AND h.timeframe IN ('D1','H4'))'''
    entries = connection.execute(query).fetchall()
    connection.close()
    result = {}
    # 严格门禁下先收集全部失败数据集，再一次性抛出，便于定位所有问题目录。
    gate_failures: list[str] = []
    for source, tf, path, expected_hash, version in entries:
        asset = 'BTC' if source.startswith('BTC') else ('ETH' if source.startswith('ETH') else 'XAU')
        full = (root / path).resolve()
        if not full.is_relative_to(root / 'processed') or any(part.startswith('.') for part in Path(path).parts):
            raise ValueError('行情索引路径越界')
        digest = hashlib.sha256(full.read_bytes()).hexdigest()
        if digest != expected_hash:
            raise ValueError('历史行情内容哈希不匹配')
        import pyarrow.parquet as parquet
        frame = pd.DataFrame(parquet.read_table(full).to_pydict()).sort_values('timestamp')
        if frame.timestamp.duplicated().any():
            raise ValueError('历史行情时间戳重复')
        if not frame.is_complete.all():
            frame = frame[frame.is_complete]
        # 保持原有元数据口径：保留原始 unique 值（含空串），门禁判断另做归一化。
        quality_status = sorted(frame.quality_status.unique().tolist()) if 'quality_status' in frame.columns else []
        quality_flags = sorted(frame.quality_flags.fillna('').unique().tolist()) if 'quality_flags' in frame.columns else []
        source_basis = sorted(frame.price_basis.unique().tolist()) if 'price_basis' in frame.columns else []
        curated, blockers = evaluate_quality_gate(quality_status, quality_flags)
        if require_curated and not curated:
            detail = '；'.join(blockers)
            gate_failures.append(
                f"{asset}/{tf}（source={source}, version={version}, "
                f"quality_status={quality_status}, quality_flags={quality_flags}）：{detail}"
            )
        records = []
        for row in frame.itertuples():
            records.append(Bar(row.timestamp.timestamp(), row.open, row.high, row.low, row.close,
                               spread=max(0, float(getattr(row, 'spread', 0) or 0)), volume=float(row.volume or 0)))
        if require_curated:
            # 严格模式通过时写入正式门禁结论。
            quality_gate = 'curated' if curated else 'blocked'
        else:
            # 探索性显式放行：绝不伪装成已核验数据。
            quality_gate = 'exploratory_override'
        result[(asset, tf)] = (records, dict(
            source=source, path=str(full), sha256=digest, version=version,
            rows=len(records), quality_status=quality_status,
            quality_flags=quality_flags,
            source_basis=source_basis,
            curated=curated, quality_gate=quality_gate,
            quality_blockers=blockers,
        ))
    if gate_failures:
        raise ValueError(
            '历史行情未通过严格数据质量门禁（require_curated=True），'
            '禁止用于正式研究与封存验收；如确需探索性分析，'
            '请显式传入 require_curated=False 或 --allow-unverified-source：\n'
            + '\n'.join(gate_failures)
        )
    return result
