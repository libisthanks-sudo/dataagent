"""LLM Provider 抽象：OpenAI 兼容协议、结构化输出与流式。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.config import Settings
from app.llm import FakeLLMProvider, LLMError, OpenAICompatibleProvider, extract_json_object
from app.llm.base import estimate_tokens, truncate_to_tokens


def _settings() -> Settings:
    return Settings(
        database_url="sqlite:///:memory:",
        llm_api_key="test-key",
        llm_base_url="https://llm.example/v1",
        llm_model="test-model",
    )


def _chat_response(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def test_extract_json_object_handles_fences_and_prose() -> None:
    assert extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json_object('好的，计划如下：{"a": 2} 以上') == {"a": 2}
    with pytest.raises(LLMError):
        extract_json_object("没有 JSON")


def test_complete_uses_json_schema_and_parses_object() -> None:
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=_chat_response('{"table": "t", "steps": []}'))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(_settings(), client=client)
    result = provider.complete(
        [{"role": "user", "content": "hi"}],
        json_schema={"type": "object"},
        budget={"output_tokens": 128},
    )
    assert result == {"table": "t", "steps": []}
    assert requests[0]["response_format"]["type"] == "json_schema"
    assert requests[0]["max_tokens"] == 128
    assert requests[0]["model"] == "test-model"


def test_complete_falls_back_to_json_object_when_schema_unsupported() -> None:
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if payload["response_format"]["type"] == "json_schema":
            return httpx.Response(400, text="response_format json_schema not supported")
        return httpx.Response(200, json=_chat_response('{"ok": true}'))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(_settings(), client=client)
    assert provider.complete(
        [{"role": "user", "content": "hi"}], json_schema={"type": "object"}
    ) == {"ok": True}
    assert len(requests) == 2
    assert requests[1]["response_format"]["type"] == "json_object"


def test_http_error_becomes_llm_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream down")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(_settings(), client=client)
    with pytest.raises(LLMError) as excinfo:
        provider.complete([{"role": "user", "content": "hi"}])
    assert excinfo.value.retryable is True
    assert excinfo.value.status_code == 503


def test_complete_text_returns_raw_content() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_response("收入合计 1000 元"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(_settings(), client=client)
    assert provider.complete_text([{"role": "user", "content": "hi"}]) == "收入合计 1000 元"


def test_stream_yields_deltas() -> None:
    events = [
        'data: {"choices":[{"delta":{"content":"收入"}}]}',
        'data: {"choices":[{"delta":{"content":"合计"}}]}',
        "data: [DONE]",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="\n\n".join(events), headers={"content-type": "text/event-stream"}
        )

    provider = OpenAICompatibleProvider(_settings(), transport=httpx.MockTransport(handler))

    async def collect() -> str:
        chunks = []
        async for chunk in provider.stream([{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
        return "".join(chunks)

    assert asyncio.run(collect()) == "收入合计"


def test_fake_provider_queues_responses_and_errors() -> None:
    provider = FakeLLMProvider(
        responses=[{"ok": 1}, LLMError("boom", retryable=False)], texts=["回答"]
    )
    assert provider.complete([{"role": "user", "content": "x"}]) == {"ok": 1}
    with pytest.raises(LLMError):
        provider.complete([{"role": "user", "content": "x"}])
    assert provider.complete_text([{"role": "user", "content": "x"}]) == "回答"


def test_token_estimation_and_truncation() -> None:
    text = "收入" * 1000
    assert estimate_tokens(text) > 0
    truncated = truncate_to_tokens(text, 100)
    assert len(truncated) < len(text)
    assert "已按令牌预算截断" in truncated
