"""LLM Provider 抽象层：统一结构化输出与流式接口。

业务代码（编排层）只依赖本模块的错误类型与 ``LLMProvider`` 协议，
不直接依赖任何供应商 SDK（架构文档 2.10 / 附录 4）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.config import Settings

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class LLMError(Exception):
    """LLM 调用失败；``retryable`` 表示是否属于瞬时故障（超时/5xx/限流）。"""

    def __init__(
        self, message: str, *, retryable: bool = True, status_code: int | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.status_code = status_code


class LLMUnavailableError(LLMError):
    """熔断打开期间的快速失败：不发起真实调用，直接走引导式降级。"""

    def __init__(self, message: str = "LLM 熔断中，已切换引导式降级") -> None:
        super().__init__(message, retryable=False)


def extract_json_object(text: str) -> dict[str, Any]:
    """从模型输出中提取 JSON 对象（容忍 ```json 围栏与前后说明文字）。"""
    cleaned = _JSON_FENCE.sub("", str(text or "").strip()).strip()
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            raise LLMError("LLM 未返回合法 JSON", retryable=True) from None
        try:
            payload = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"LLM 返回的 JSON 无法解析：{exc}", retryable=True) from exc
    if not isinstance(payload, dict):
        raise LLMError("LLM 返回的 JSON 不是对象", retryable=True)
    return payload


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：中文按 ~1.5 字符/token，英文按 ~4 字符/token。

    MVP 不引入 tokenizer 依赖；估算偏保守（宁少勿多），预算按此截断。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    other = len(text) - cjk
    return max(1, int(cjk / 1.5 + other / 4))


_TRUNCATION_MARK = "\n…（已按令牌预算截断）"


def truncate_to_tokens(text: str, budget: int) -> str:
    """按估算 token 预算截断文本（保留开头，尾部加省略标记）。

    省略标记本身也计入预算，保证返回值不超过 ``budget``（调用方据此做硬预算）。
    """
    if budget <= 0:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    marker_tokens = estimate_tokens(_TRUNCATION_MARK)
    prefix_budget = max(0, budget - marker_tokens)
    # 用二分法找到满足预算的最大前缀，避免逐字符扫描
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle]) <= prefix_budget:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        return text[: max(1, budget)]  # 预算小到放不下标记时至少保留开头
    result = text[:low] + _TRUNCATION_MARK
    # 估算按片段取整，拼接后可能比预算多出 1–2 token；逐字符收紧保证硬上限。
    while low > 0 and estimate_tokens(result) > budget:
        low -= 1
        result = text[:low] + _TRUNCATION_MARK
    return result


def create_llm_provider(settings: Settings) -> Any | None:
    """按配置创建 Provider；未配置 API Key 时返回 None（走模板降级）。"""
    if not settings.llm_api_key:
        return None
    from app.llm.openai_compat import OpenAICompatibleProvider

    return OpenAICompatibleProvider(settings)


__all__ = [
    "LLMError",
    "create_llm_provider",
    "estimate_tokens",
    "extract_json_object",
    "truncate_to_tokens",
]
