"""P3 加固：LLM 瞬时重试、熔断、定时探测恢复、输入预算兜底与用量计量。"""

from __future__ import annotations

from typing import Any

from app.domain.orchestrator import OrchestratorServiceImpl
from app.jobs.pool import JobManager
from app.llm import FakeLLMProvider, LLMCircuitBreaker, LLMError
from app.models.entities import Dataset

VALID_PLAN: dict[str, Any] = {
    "table": "销售明细",
    "intent": "query",
    "steps": [
        {
            "id": "step_1",
            "type": "group_agg",
            "dimensions": ["渠道"],
            "metrics": [{"column": "收入", "function": "sum"}],
        }
    ],
}


def _orchestrator(app) -> OrchestratorServiceImpl:
    orchestrator: OrchestratorServiceImpl = app.state.orchestrator
    orchestrator.job_manager = JobManager()
    return orchestrator


def _owner(app):
    user = app.state.auth.authenticate("owner@example.com", "password123")
    assert user is not None
    return user


def _dataset(app, dataset_id: str) -> Dataset:
    with app.state.session_factory() as db:
        dataset = db.get(Dataset, dataset_id)
        assert dataset is not None
        return dataset


def _setup(app, dataset: dict[str, Any]):
    orchestrator = _orchestrator(app)
    user = _owner(app)
    session = orchestrator.create_session(user, _dataset(app, dataset["id"]), None)
    return orchestrator, user, session


def test_retryable_error_is_retried_once_then_succeeds(app, sales_dataset) -> None:
    orchestrator, user, session = _setup(app, sales_dataset)
    fake = FakeLLMProvider(responses=[LLMError("gateway timeout", retryable=True), VALID_PLAN])
    orchestrator.llm = fake

    result = orchestrator.on_user_message(user, session["id"], "各渠道收入")

    assert result["degraded"] is False
    assert len(fake.calls) == 2
    usage = orchestrator.llm_status()["usage"]
    assert usage["calls"] == 2
    assert usage["retries"] == 1
    assert usage["failed_calls"] == 1


def test_non_retryable_error_is_not_retried(app, sales_dataset) -> None:
    orchestrator, user, session = _setup(app, sales_dataset)
    fake = FakeLLMProvider(responses=[LLMError("invalid request", retryable=False)])
    orchestrator.llm = fake

    result = orchestrator.on_user_message(user, session["id"], "各渠道收入")

    assert result["degraded"] is True
    assert len(fake.calls) == 1
    assert orchestrator.llm_status()["usage"]["retries"] == 0


def test_circuit_opens_and_periodic_probe_recovers(app, sales_dataset) -> None:
    orchestrator, user, session = _setup(app, sales_dataset)
    clock = [1000.0]
    orchestrator._llm_breaker = LLMCircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=60,
        max_retries=0,
        clock=lambda: clock[0],
    )
    fake = FakeLLMProvider(responses=[LLMError("upstream down", retryable=True)])
    orchestrator.llm = fake

    first = orchestrator.on_user_message(user, session["id"], "各渠道收入")
    assert first["degraded"] is True
    status = orchestrator.llm_status()
    assert status["llm_state"] == "open"
    assert status["mode"] == "guided"
    assert status["retry_after_seconds"] == 60

    # 熔断打开期间不再发起真实调用，直接走模板
    calls_before = len(fake.calls)
    second = orchestrator.on_user_message(user, session["id"], "各区域收入")
    assert second["degraded"] is True
    assert len(fake.calls) == calls_before

    # 冷却期结束：定时探测成功 → 恢复对话模式
    clock[0] += 61
    fake.texts.append("pong")
    assert orchestrator.probe_llm() is True
    assert orchestrator.llm_status()["mode"] == "assistant"

    fake.responses.append(VALID_PLAN)
    third = orchestrator.on_user_message(user, session["id"], "各渠道收入")
    assert third["degraded"] is False


def test_degraded_mode_reports_probe_not_needed(app, sales_dataset) -> None:
    orchestrator, _user, _session = _setup(app, sales_dataset)
    orchestrator.llm = None
    assert orchestrator.probe_llm() is False
    status = orchestrator.llm_status()
    assert status["mode"] == "guided"
    assert status["llm_configured"] is False


def test_input_budget_is_enforced_before_call(app) -> None:
    orchestrator: OrchestratorServiceImpl = app.state.orchestrator
    captured: dict[str, list[dict[str, str]]] = {}

    def call(messages: list[dict[str, str]]) -> dict[str, bool]:
        captured["messages"] = messages
        return {"ok": True}

    messages = [
        {"role": "system", "content": "系统提示"},
        {"role": "user", "content": "长" * 5000},
    ]
    orchestrator._invoke_llm(call, messages, budget={"input_tokens": 300, "output_tokens": 16})

    assert captured["messages"]
    estimated = orchestrator.context_builder.estimated_tokens(captured["messages"])
    assert estimated <= 300


def test_result_cache_stats_are_reported(app, sales_dataset) -> None:
    orchestrator, user, session = _setup(app, sales_dataset)
    first = orchestrator.on_user_message(user, session["id"], "各渠道收入")
    orchestrator.confirm_plan(user, session["id"], first["plan"]["id"], approved=True)
    second = orchestrator.on_user_message(user, session["id"], "各渠道收入")
    orchestrator.confirm_plan(user, session["id"], second["plan"]["id"], approved=True)

    stats = orchestrator.llm_status()["result_cache"]
    assert stats["hits"] == 1
    assert stats["misses"] == 1


def test_capabilities_api_exposes_p3_metrics(auth_client, sales_dataset) -> None:
    created = auth_client.post("/api/sessions", json={"dataset_id": sales_dataset["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    response = auth_client.get(f"/api/sessions/{session_id}/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["llm_state"] in {"closed", "open", "half_open"}
    assert {"calls", "retries", "failed_calls", "input_tokens_est", "output_tokens_est"} <= set(
        body["usage"]
    )
    assert {"hits", "misses"} <= set(body["result_cache"])
