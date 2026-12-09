"""Orchestrator 编排（P1 交付）。

职责：会话/多轮上下文（filter 栈）、意图识别、LLM 计划生成、预览确认调度、
执行分发、结论合成。接口见 ``app.domain.interfaces.OrchestratorService``。
P0 仅落接口锚点与目录，不实现。
"""
