"""OpenAI 兼容协议实现（内部网关 / 多家供应商可配置切换）。

- 结构化输出：优先 ``response_format=json_schema``，网关不支持时自动降级为
  ``json_object``（schema 同时写在提示词里，双重约束）；
- 流式：``stream=true`` 的 SSE 增量；
- 业务层只看到 ``LLMProvider`` 协议，不感知 httpx 与供应商字段。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterable, Mapping
from typing import Any

import httpx

from app.config import Settings
from app.llm.base import LLMError, extract_json_object


class OpenAICompatibleProvider:
    """OpenAI ``/chat/completions`` 兼容实现。"""

    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.Client | None = None,
        transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.base_url = settings.llm_base_url.rstrip("/")
        self._client = client
        # 测试注入：让同步/流式都走同一个 MockTransport，避免真实网络
        self._transport = transport

    # ------------------------------------------------------------------
    # 结构化输出
    # ------------------------------------------------------------------
    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        json_schema: Mapping[str, Any] | None = None,
        budget: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        content = self._chat(messages, json_schema=json_schema, budget=budget)
        return extract_json_object(content)

    def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        budget: Mapping[str, int] | None = None,
    ) -> str:
        return self._chat(messages, json_schema=None, budget=budget)

    # ------------------------------------------------------------------
    # 流式
    # ------------------------------------------------------------------
    async def stream(self, messages: list[dict[str, str]]) -> AsyncIterable[str]:
        payload: dict[str, Any] = {
            "model": self.settings.llm_model,
            "messages": messages,
            "temperature": self.settings.llm_temperature,
            "max_tokens": self.settings.llm_output_token_budget,
            "stream": True,
        }
        url = f"{self.base_url}/chat/completions"
        headers = self._headers()
        try:
            async with (
                httpx.AsyncClient(
                    timeout=self.settings.llm_timeout_seconds, transport=self._transport
                ) as client,
                client.stream("POST", url, json=payload, headers=headers) as response,
            ):
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace")
                    raise _http_error(response.status_code, body)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:") :].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    text = delta.get("content")
                    if text:
                        yield str(text)
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM 流式请求失败：{exc}", retryable=True) from exc

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_schema: Mapping[str, Any] | None,
        budget: Mapping[str, int] | None,
    ) -> str:
        output_tokens = int(
            (budget or {}).get("output_tokens", self.settings.llm_output_token_budget)
        )
        payload: dict[str, Any] = {
            "model": self.settings.llm_model,
            "messages": messages,
            "temperature": self.settings.llm_temperature,
            "max_tokens": output_tokens,
        }
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "analysis_plan",
                    "schema": dict(json_schema),
                    "strict": False,
                },
            }
        try:
            response = self._post(payload)
            if (
                response.status_code == 400
                and "response_format" in payload
                and _response_format_unsupported(response.text)
            ):
                # 网关不支持 json_schema：退回 json_object，提示词里仍带 schema
                payload["response_format"] = {"type": "json_object"}
                response = self._post(payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM 请求失败：{exc}", retryable=True) from exc

        if response.status_code >= 400:
            raise _http_error(response.status_code, response.text)
        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise LLMError("LLM 响应结构不合法", retryable=True) from exc
        return str(content or "")

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        url = f"{self.base_url}/chat/completions"
        if self._client is not None:
            return self._client.post(url, json=payload, headers=self._headers())
        with httpx.Client(timeout=self.settings.llm_timeout_seconds) as client:
            return client.post(url, json=payload, headers=self._headers())

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.llm_api_key or ''}",
            "Content-Type": "application/json",
        }


def _http_error(status_code: int, body: str) -> LLMError:
    retryable = status_code >= 500 or status_code == 429
    return LLMError(
        f"LLM 返回 HTTP {status_code}：{body[:300]}",
        retryable=retryable,
        status_code=status_code,
    )


def _response_format_unsupported(body: str) -> bool:
    text = str(body or "").lower()
    return "response_format" in text or "json_schema" in text


__all__ = ["OpenAICompatibleProvider"]
