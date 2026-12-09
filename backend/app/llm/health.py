"""LLM 熔断器与调用计量（架构文档 2.9 / 2.6，P3 加固）。

状态机：``closed``（正常）→ 连续失败达到阈值 → ``open``（引导式降级）→
冷却期结束 → ``half_open``（放行一次探测）→ 成功回 ``closed`` / 失败重新 ``open``。

熔断状态保存在进程内（单实例 MVP）；重启后重新探测。用量计量同样只保存
进程内累计值，用于 ``/capabilities`` 的成本可观测性，不落库、不含数据原文。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

STATE_CLOSED = "closed"
STATE_OPEN = "open"
STATE_HALF_OPEN = "half_open"


class LLMCircuitBreaker:
    """线程安全的熔断器 + 调用用量计数器。"""

    def __init__(
        self,
        *,
        failure_threshold: int = 2,
        cooldown_seconds: float = 60.0,
        max_retries: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.max_retries = max(0, int(max_retries))
        self._clock = clock
        self._lock = threading.Lock()
        self._state = STATE_CLOSED
        self._failures = 0
        self._open_until = 0.0
        self._probe_in_flight = False
        self._last_error: str | None = None
        # 用量计量（估算 token，不含提示词/数据原文）
        self._calls = 0
        self._retries = 0
        self._failed_calls = 0
        self._input_tokens = 0
        self._output_tokens = 0

    # ------------------------------------------------------------------
    # 状态机
    # ------------------------------------------------------------------
    def is_available(self) -> bool:
        """状态查询：不占用半开探测名额（供 ``/capabilities`` 使用）。"""
        with self._lock:
            if self._state == STATE_CLOSED:
                return True
            if self._state == STATE_OPEN:
                return self._clock() >= self._open_until
            return not self._probe_in_flight

    def acquire(self) -> bool:
        """获取一次调用许可；``open`` 冷却结束后首个调用转为半开探测。"""
        with self._lock:
            if self._state == STATE_CLOSED:
                return True
            now = self._clock()
            if self._state == STATE_OPEN:
                if now < self._open_until:
                    return False
                self._state = STATE_HALF_OPEN
            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True

    def needs_probe(self) -> bool:
        """是否需要主动探测（``open`` 且冷却期已结束）。"""
        with self._lock:
            return self._state == STATE_OPEN and self._clock() >= self._open_until

    def record_success(self) -> None:
        with self._lock:
            self._state = STATE_CLOSED
            self._failures = 0
            self._open_until = 0.0
            self._probe_in_flight = False
            self._last_error = None

    def abort_probe(self) -> None:
        """非 LLM 异常逃逸时归还半开探测名额（不计数为熔断失败）。"""
        with self._lock:
            self._probe_in_flight = False

    def record_failure(self, error: BaseException | str) -> None:
        with self._lock:
            self._failures += 1
            self._failed_calls += 1
            self._last_error = _brief(error)
            self._probe_in_flight = False
            if self._state == STATE_HALF_OPEN or self._failures >= self.failure_threshold:
                self._state = STATE_OPEN
                self._open_until = self._clock() + self.cooldown_seconds

    def allow_retry(self, attempts_made: int) -> bool:
        """是否允许对本次调用再重试一次（``attempts_made`` 为已发生的重试次数）。"""
        if attempts_made >= self.max_retries:
            return False
        with self._lock:
            self._retries += 1
        return True

    # ------------------------------------------------------------------
    # 用量计量
    # ------------------------------------------------------------------
    def record_attempt(self) -> None:
        with self._lock:
            self._calls += 1

    def record_usage(self, *, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            self._input_tokens += max(0, int(input_tokens))
            self._output_tokens += max(0, int(output_tokens))

    # ------------------------------------------------------------------
    # 快照
    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            retry_after = max(0, round(self._open_until - now)) if self._state == STATE_OPEN else 0
            available = self._state == STATE_CLOSED or (
                self._state == STATE_OPEN and now >= self._open_until
            )
            return {
                "state": self._state,
                "available": available,
                "failures": self._failures,
                "retry_after_seconds": retry_after,
                "last_error": self._last_error if not available else None,
                "usage": {
                    "calls": self._calls,
                    "retries": self._retries,
                    "failed_calls": self._failed_calls,
                    "input_tokens_est": self._input_tokens,
                    "output_tokens_est": self._output_tokens,
                },
            }


def _brief(error: BaseException | str) -> str:
    if isinstance(error, BaseException):
        return (str(error) or error.__class__.__name__)[:300]
    return str(error)[:300]


__all__ = [
    "STATE_CLOSED",
    "STATE_HALF_OPEN",
    "STATE_OPEN",
    "LLMCircuitBreaker",
]
