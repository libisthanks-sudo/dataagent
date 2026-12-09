"""异步任务池与 job 状态机（P1 交付）。

P0 已建 ``jobs`` 表并定义状态机字段（pending/running/succeeded/failed/timeout），
执行器在 P1 接入。MVP 使用进程内 asyncio 任务池。
"""
