"""进程内 asyncio 任务池：计划执行在后台线程推进，事件经 SSE 推送。

MVP 并发 < 20，进程内执行足够（架构文档 2.9）；演进为独立 worker 时
job 表与状态机保持不变。无事件循环（同步脚本/单测）时退化为同步执行。

``bind_loop`` 由应用启动时注入主事件循环：这样即使调用方在同步路由或
工作线程里（``asyncio.to_thread``），也能把后台任务安全地投递回主循环。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("dataagent.jobs")


class JobManager:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
        """有可用事件循环则后台执行并返回 True；否则返回 False（调用方同步执行）。"""
        loop = self._loop
        if loop is not None and loop.is_running() and not loop.is_closed():
            loop.call_soon_threadsafe(self._spawn, loop, fn, args, kwargs)
            return True
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._spawn(running, fn, args, kwargs)
        return True

    def _spawn(
        self,
        loop: asyncio.AbstractEventLoop,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        async def runner() -> Any:
            return await asyncio.to_thread(fn, *args, **kwargs)

        task = loop.create_task(runner())
        self._tasks.add(task)

        def _done(completed: asyncio.Task[Any]) -> None:
            self._tasks.discard(completed)
            try:
                completed.result()
            except Exception:  # pragma: no cover - 任务内部已更新失败状态
                logger.exception("后台任务异常退出")

        task.add_done_callback(_done)

    def run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """便捷入口：能后台则后台，否则同步执行。"""
        if self.submit(fn, *args, **kwargs):
            return None
        return fn(*args, **kwargs)

    async def drain(self, timeout: float = 30.0) -> None:
        """等待所有后台任务结束（测试/优雅停机用）。"""
        if not self._tasks:
            return
        await asyncio.wait(set(self._tasks), timeout=timeout)


__all__ = ["JobManager"]
