"""进程内 SSE 事件总线（按会话缓冲 + 条件变量唤醒）。

设计取舍：MVP 单实例部署（架构文档 2.8），SSE 只需同进程内广播；
缓冲区允许前端在确认计划之后才连接流，也能从 ``Last-Event-ID`` 续传。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import UTC, datetime
from typing import Any

_MAX_EVENTS_PER_SESSION = 2000


class SessionEventBus:
    def __init__(self, max_events: int = _MAX_EVENTS_PER_SESSION) -> None:
        self._buffers: dict[str, deque[dict[str, Any]]] = {}
        self._counters: dict[str, int] = {}
        self._condition = threading.Condition()
        self._max_events = max_events

    def publish(self, session_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._condition:
            seq = self._counters.get(session_id, 0) + 1
            self._counters[session_id] = seq
            event = {
                "seq": seq,
                "type": event_type,
                "data": data,
                "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            }
            buffer = self._buffers.setdefault(session_id, deque(maxlen=self._max_events))
            buffer.append(event)
            self._condition.notify_all()
            return event

    def replay(self, session_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._condition:
            buffer = self._buffers.get(session_id)
            if not buffer:
                return []
            return [event for event in buffer if event["seq"] > after_seq]

    def wait(
        self,
        session_id: str,
        after_seq: int,
        *,
        timeout: float = 25.0,
    ) -> list[dict[str, Any]]:
        """等待新事件；超时返回空列表（调用方发送 keepalive）。"""
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                buffer = self._buffers.get(session_id)
                events = [event for event in buffer if event["seq"] > after_seq] if buffer else []
                if events:
                    return events
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._condition.wait(remaining)

    def current_seq(self, session_id: str) -> int:
        """返回该会话当前已发布的最大事件序号（0 表示尚无事件）。

        客户端可用它作为新的 SSE 起点，避免重放历史事件（多轮对话时
        上一轮的 ``done`` 会让新连接立即关闭）。
        """
        with self._condition:
            return self._counters.get(session_id, 0)

    def clear(self, session_id: str) -> None:
        with self._condition:
            self._buffers.pop(session_id, None)
            self._counters.pop(session_id, None)


def format_sse(event: dict[str, Any]) -> str:
    """SSE 帧：id + event + data（JSON 单行）。"""
    import json

    payload = json.dumps(event.get("data") or {}, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event['seq']}\nevent: {event['type']}\ndata: {payload}\n\n"


__all__ = ["SessionEventBus", "format_sse"]
