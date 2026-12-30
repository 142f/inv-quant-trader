"""统一告警通道：本地 JSONL、标准输出与飞书/通用 Webhook。

设计原则：
- 告警发送失败只降级为本地记录或静默，绝不阻断交易主流程。
- 同一业务键在限流窗口内只发送一次，避免周期循环重复轰炸。
- 未配置 Webhook 时只使用本地文件和标准输出，不发起网络请求。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from inv.paths import project_root

DEFAULT_STATE_DIR = project_root() / "运行状态"
DEFAULT_ALERT_DIR = DEFAULT_STATE_DIR
DEFAULT_ALERT_FILE = "告警记录.jsonl"
DEFAULT_DEDUP_WINDOW = 300.0
WEBHOOK_TIMEOUT = 5.0
_SENSITIVE_KEY_PARTS = ("password", "passwd", "secret", "api_key", "access_key",
                        "authorization", "webhook", "token")


def _redact(value: Any) -> Any:
    """递归脱敏上下文中的常见凭证字段；只处理字典和列表。"""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            lower = str(key).lower()
            if any(part in lower for part in _SENSITIVE_KEY_PARTS):
                result[key] = "***"
            else:
                result[key] = _redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def _parse_webhooks(raw: str | None) -> list[str]:
    if not raw:
        return []
    urls = []
    for item in str(raw).replace(";", ",").split(","):
        url = item.strip()
        if url and url not in urls:
            urls.append(url)
    return urls


def configured_webhooks(env: dict[str, str] | None = None) -> list[str]:
    """从环境变量读取 Webhook；不返回 URL 本身给日志或自检输出。"""
    values = env if env is not None else os.environ
    urls: list[str] = []
    for name in ("INV_ALERT_WEBHOOK", "INV_FEISHU_WEBHOOK"):
        urls.extend(_parse_webhooks(values.get(name)))
    return list(dict.fromkeys(urls))


def _stable_context_key(context: dict[str, Any] | None) -> str:
    if not context:
        return ""
    try:
        return json.dumps(_redact(context), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(sorted(str(k) for k in context))


class AlertChannel:
    """线程安全的多渠道告警发送器。"""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        webhooks: Iterable[str] | None = None,
        dedup_window: float = DEFAULT_DEDUP_WINDOW,
        stdout: bool = True,
        clock: Callable[[], float] = time.time,
    ):
        self.state_dir = Path(state_dir) if state_dir is not None else DEFAULT_ALERT_DIR
        self.alert_dir = self.state_dir / "告警"
        self.alert_file = self.alert_dir / DEFAULT_ALERT_FILE
        self.webhooks = list(webhooks) if webhooks is not None else configured_webhooks()
        self.dedup_window = max(0.0, float(dedup_window))
        self.stdout = bool(stdout)
        self._clock = clock
        self._lock = threading.RLock()
        self._last_sent: dict[str, float] = {}

    def _build_event(self, level: str, title: str, message: str,
                     context: dict[str, Any] | None, key: str | None) -> dict[str, Any]:
        now = self._clock()
        return {
            "ts": now,
            "time": datetime.fromtimestamp(now, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S%z"),
            "level": str(level or "INFO").upper(),
            "title": str(title or ""),
            "message": str(message or ""),
            "context": _redact(context or {}),
            "key": key or "",
            "channels": ["stdout", "local"] + (["webhook"] if self.webhooks else []),
        }

    def _dedup_key(self, event: dict[str, Any], explicit_key: str | None) -> str:
        if explicit_key:
            return str(explicit_key)
        return "|".join((event["level"], event["title"], event["message"],
                         _stable_context_key(event["context"])))

    def _should_send(self, dedup_key: str, now: float) -> bool:
        if self.dedup_window <= 0:
            return True
        with self._lock:
            last = self._last_sent.get(dedup_key)
            if last is not None and now - last < self.dedup_window:
                return False
            self._last_sent[dedup_key] = now
            return True

    def _append_local(self, event: dict[str, Any]) -> bool:
        try:
            self.alert_file.parent.mkdir(parents=True, exist_ok=True)
            with self.alert_file.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            return True
        except OSError:
            return False

    def _send_webhook(self, url: str, event: dict[str, Any]) -> bool:
        try:
            payload = json.dumps({
                "msg_type": "text",
                "content": {"text": f"[{event['level']}] {event['title']}\n{event['message']}"},
                "event": event,
            }, ensure_ascii=False).encode("utf-8")
            request = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT):
                return True
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            # 网络失败不抛异常；本地 JSONL 已保留告警内容。
            return False

    def send(self, level: str, title: str, message: str,
             context: dict[str, Any] | None = None, *, key: str | None = None) -> dict[str, Any]:
        """发送告警。返回发送结果摘要；任何异常都被转换为失败结果。"""
        event = self._build_event(level, title, message, context, key)
        now = float(event["ts"])
        dedup_key = self._dedup_key(event, key)
        event["dedup_key"] = dedup_key
        if not self._should_send(dedup_key, now):
            event["sent"] = False
            event["reason"] = "deduped"
            return event

        local_ok = self._append_local(event)
        webhook_results = []
        for url in self.webhooks:
            webhook_results.append(self._send_webhook(url, event))

        if self.stdout:
            try:
                print(f"[告警][{event['level']}] {event['title']}：{event['message']}", flush=True)
            except Exception:
                pass

        event["sent"] = bool(local_ok or any(webhook_results))
        event["local_ok"] = local_ok
        event["webhook_ok"] = webhook_results
        if not event["sent"]:
            event["reason"] = "all_channels_failed"
        return event


_DEFAULT_CHANNEL: AlertChannel | None = None
_DEFAULT_LOCK = threading.Lock()


def get_alert_channel() -> AlertChannel:
    """获取进程内默认告警通道（懒加载，便于测试重置）。"""
    global _DEFAULT_CHANNEL
    with _DEFAULT_LOCK:
        if _DEFAULT_CHANNEL is None:
            _DEFAULT_CHANNEL = AlertChannel()
        return _DEFAULT_CHANNEL


def configure_alert_channel(channel: AlertChannel | None) -> None:
    """替换默认通道；传 None 恢复懒加载默认值。"""
    global _DEFAULT_CHANNEL
    with _DEFAULT_LOCK:
        _DEFAULT_CHANNEL = channel


def reset_alert_channel() -> None:
    configure_alert_channel(None)


def alert_from_config(config: dict[str, Any] | None = None, *,
                      state_dir: str | Path | None = None,
                      dedup_window: float | None = None) -> AlertChannel:
    """根据可选配置构造告警通道。

    公开运行配置当前不新增 alert 段；保留 config 参数是为了兼容后续显式配置。
    Webhook 仍只来自环境变量，避免把密钥写入仓库配置。
    """
    alert_config = {}
    if isinstance(config, dict) and isinstance(config.get("alert"), dict):
        alert_config = config["alert"]
    return AlertChannel(
        state_dir=state_dir or alert_config.get("state_dir"),
        dedup_window=dedup_window if dedup_window is not None
        else float(alert_config.get("dedup_window", DEFAULT_DEDUP_WINDOW)),
        stdout=bool(alert_config.get("stdout", True)),
    )


def send_alert(level: str, title: str, message: str,
               context: dict[str, Any] | None = None, *, key: str | None = None) -> dict[str, Any]:
    """模块级安全告警入口；调用方不需要 try/except。"""
    try:
        return get_alert_channel().send(level, title, message, context, key=key)
    except Exception as exc:  # 告警本身绝不能影响交易主流程
        return {"sent": False, "reason": f"alert_error:{type(exc).__name__}"}
