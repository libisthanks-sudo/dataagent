"""测试用 LLM Provider：按顺序回放预置响应，支持模拟故障与流式分片。"""

from __future__ import annotations

from collections.abc import AsyncIterable, Mapping
from typing import Any

from app.llm.base import LLMError


class FakeLLMProvider:
    """``responses`` 为 ``complete`` 的 JSON 响应队列；``texts`` 为文本回答队列。

    队列元素可以是 ``dict`` / ``str`` / ``Exception``：
    - dict → JSON 对象；str → 自动包成 ``{"answer": str}``；
    - Exception → 调用时抛出（用于验证降级与重试）。
    """

    def __init__(
        self,
        responses: list[Any] | None = None,
        texts: list[str] | None = None,
    ) -> None:
        self.responses = list(responses or [])
        self.texts = list(texts or [])
        self.calls: list[dict[str, Any]] = []
        self.text_calls: list[list[dict[str, str]]] = []
        self.stream_calls: list[list[dict[str, str]]] = []

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        json_schema: Mapping[str, Any] | None = None,
        budget: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"messages": messages, "json_schema": json_schema, "budget": budget})
        if not self.responses:
            raise LLMError("FakeLLMProvider 没有预置响应", retryable=False)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict):
            return item
        return {"answer": str(item)}

    def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        budget: Mapping[str, int] | None = None,
    ) -> str:
        self.text_calls.append(messages)
        if not self.texts:
            raise LLMError("FakeLLMProvider 没有预置文本响应", retryable=False)
        item = self.texts.pop(0)
        if isinstance(item, Exception):
            raise item
        return str(item)

    async def stream(self, messages: list[dict[str, str]]) -> AsyncIterable[str]:
        self.stream_calls.append(messages)
        if not self.texts:
            raise LLMError("FakeLLMProvider 没有预置文本响应", retryable=False)
        item = self.texts.pop(0)
        if isinstance(item, Exception):
            raise item
        text = str(item)
        for index in range(0, len(text), 8):
            yield text[index : index + 8]


__all__ = ["FakeLLMProvider"]
