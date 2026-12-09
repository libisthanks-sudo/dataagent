"""ContextBuilder：令牌预算、画像压缩、历史轮次丢弃。"""

from __future__ import annotations

from app.config import Settings
from app.domain.execution.profile import build_dataset_profile
from app.domain.orchestrator.context import ContextBuilder
from app.llm.base import estimate_tokens
from tests.execution_helpers import sales_profile_dict


def _builder(**overrides) -> ContextBuilder:
    defaults = {
        "database_url": "sqlite:///:memory:",
        "llm_input_token_budget": 2_000,
        "llm_profile_token_budget": 600,
        "llm_history_turns": 2,
    }
    defaults.update(overrides)
    return ContextBuilder(Settings(**defaults))


def test_plan_messages_fit_budget_and_include_profile() -> None:
    builder = _builder()
    dataset = build_dataset_profile(sales_profile_dict())
    messages = builder.plan_messages(
        dataset=dataset,
        question="上月各渠道收入占比",
        filters=[{"column": "月份", "op": "eq", "value": "2026-04"}],
    )
    total = sum(estimate_tokens(message["content"]) for message in messages)
    assert total <= 2_000
    assert messages[0]["role"] == "system"
    assert messages[-1]["role"] == "user"
    assert "上月各渠道收入占比" in messages[-1]["content"]
    assert "收入" in messages[-1]["content"]
    assert "2026-04" in messages[-1]["content"]


def test_history_drops_oldest_turns_first() -> None:
    # 预算包含系统提示（含数据边界安全规则）；这里验证「先丢最老轮次」的
    # 行为，故给足容纳最近一轮的空间。
    builder = _builder(llm_input_token_budget=1_200, llm_profile_token_budget=200)
    dataset = build_dataset_profile(sales_profile_dict())
    history = [
        {"role": "user", "content": "OLD-TURN-SENTINEL " + "旧问题" * 80},
        {"role": "assistant", "content": "旧回答" * 80},
        {"role": "user", "content": "最近一轮问题"},
        {"role": "assistant", "content": "最近一轮回答"},
    ]
    messages = builder.plan_messages(dataset=dataset, question="本月收入", history=history)
    joined = "\n".join(message["content"] for message in messages)
    assert "最近一轮问题" in joined
    assert "OLD-TURN-SENTINEL" not in joined
    assert sum(estimate_tokens(item["content"]) for item in messages) <= 1_200


def test_profile_digest_is_compressed_to_budget() -> None:
    builder = _builder(llm_profile_token_budget=120)
    dataset = build_dataset_profile(sales_profile_dict())
    digest = builder.profile_digest(dataset, max_tokens=120)
    assert estimate_tokens(digest) <= 120
    assert "销售明细" in digest


def test_answer_messages_contain_results_and_notes() -> None:
    builder = _builder()
    messages = builder.answer_messages(
        question="上月各渠道收入",
        plan_summary="筛选 → 分组",
        results=[
            {
                "step_id": "step_2",
                "columns": ["渠道", "收入_sum"],
                "rows": [{"渠道": "电商", "收入_sum": 10100.0}],
            }
        ],
        notes=["示例降级提示"],
    )
    joined = "\n".join(message["content"] for message in messages)
    assert "电商" in joined
    assert "示例降级提示" in joined
    assert messages[0]["content"].startswith("你是数据分析师")
