"""执行与风控状态的原子存储；损坏时拒绝启动，不静默清空幂等记录。"""
import json
import os
from pathlib import Path
from typing import Any


def order_fill_fields(request: dict[str, Any] | None, result: Any) -> dict[str, float | int | None]:
    """从 MT5 回执提取请求量、成交量、剩余量与均价。

    旧假对象没有成交量/均价字段时，完全成交按请求量兼容；部分成交必须由回执显式提供
    filled_volume/volume，避免把未知回执误记为全部成交。
    """
    request = request if isinstance(request, dict) else {}
    requested = request.get("volume")
    try:
        requested_volume = float(requested) if requested is not None else 0.0
    except (TypeError, ValueError):
        requested_volume = 0.0

    explicit_filled = getattr(result, "filled_volume", None)
    explicit_remaining = getattr(result, "remaining_volume", None)
    avg_price = getattr(result, "avg_price", None)
    if avg_price is None:
        avg_price = getattr(result, "price", None)
    if avg_price is None:
        request_obj = getattr(result, "request", None)
        avg_price = getattr(request_obj, "price", None)

    reported_volume = getattr(result, "volume", None)
    if reported_volume is None:
        request_obj = getattr(result, "request", None)
        reported_volume = getattr(request_obj, "volume", None)

    retcode = int(getattr(result, "retcode", -1) or -1)
    if explicit_filled is not None:
        filled = float(explicit_filled)
    elif retcode == 10009:  # DONE：旧测试假对象通常只给 retcode/order/comment
        filled = requested_volume
    elif retcode == 10010 and reported_volume is not None:
        # 部分成交回执的 volume 在部分券商实现中表示本次成交量；显式字段优先。
        filled = float(reported_volume)
    else:
        filled = 0.0

    if explicit_remaining is not None:
        remaining = float(explicit_remaining)
    else:
        remaining = max(0.0, requested_volume - filled)
    if avg_price is not None:
        try:
            avg_price = float(avg_price)
        except (TypeError, ValueError):
            avg_price = None

    return {
        "requested_volume": requested_volume,
        "filled_volume": max(0.0, filled),
        "remaining_volume": remaining,
        "avg_price": avg_price,
    }


def update_execution_journal_fill(store: "ExecutionStateStore", order: Any,
                                  fill_fields: dict[str, Any]) -> None:
    """把成交字段补写到 execution_journal 中匹配订单号的记录。"""
    if not order:
        return
    journal = store.get("execution_journal")
    if not isinstance(journal, dict):
        return
    changed = False
    for row in journal.values():
        if not isinstance(row, dict) or row.get("order") != order:
            continue
        row.update(fill_fields)
        changed = True
    if changed:
        store.set("execution_journal", journal)


class ExecutionStateStore:
    def __init__(self,path,*,exclusive=False):
        self.path=Path(path)
        self._lock=None
        if exclusive:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            self._lock=self.path.with_suffix('.lock').open('a+b')
            if self._lock.tell()==0:
                self._lock.write(b'0')
                self._lock.flush()
            self._lock.seek(0)
            try:
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(self._lock.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(self._lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:
                self._lock.close()
                self._lock=None
                raise RuntimeError('同一执行状态已有运行进程，拒绝重复启动') from None
        self.values=json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
        if not isinstance(self.values,dict): raise ValueError('执行状态文件格式无效')

    def get(self,key):
        return self.values.get(key)

    def set(self,key,value):
        self.values[key]=value

    def flush(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        temporary=self.path.with_suffix('.writing')
        with temporary.open('w',encoding='utf-8') as stream:
            json.dump(self.values,stream,ensure_ascii=False,allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary,self.path)

    def close(self):
        if self._lock is not None:
            self._lock.close()
            self._lock=None
