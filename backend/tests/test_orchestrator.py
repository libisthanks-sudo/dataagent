"""Orchestrator：预览确认、执行/缓存、LLM 修订重试与模板降级、多轮上下文。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.domain.orchestrator import OrchestratorServiceImpl
from app.errors import ConflictError, PlanValidationError, SessionNotFoundError
from app.jobs.pool import JobManager
from app.llm import FakeLLMProvider, LLMError
from app.models.entities import ChatSession, PlanRecord, TraceEntry


def _orchestrator(app) -> OrchestratorServiceImpl:
    orchestrator: OrchestratorServiceImpl = app.state.orchestrator
    # 单测里不依赖事件循环：让 _submit 直接同步执行，断言确定
    orchestrator.job_manager = JobManager()
    return orchestrator


def _owner(app):
    user = app.state.auth.authenticate("owner@example.com", "password123")
    assert user is not None
    return user


def _other(app):
    user = app.state.auth.authenticate("other@example.com", "password123")
    assert user is not None
    return user


def _dataset(app, dataset_id: str):
    with app.state.session_factory() as db:
        from app.models.entities import Dataset

        return db.get(Dataset, dataset_id)


def _create_session(app, dataset: dict[str, Any]):
    orchestrator = _orchestrator(app)
    user = _owner(app)
    session = orchestrator.create_session(user, _dataset(app, dataset["id"]), None)
    return orchestrator, user, session


def test_preview_flow_executes_and_records_trace(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "上月各渠道收入占比")
    assert result["plan"] is not None
    assert result["plan"]["status"] == "pending_confirmation"
    assert [step["type"] for step in result["plan"]["steps"]] == ["filter", "group_agg", "sort"]
    plan_id = result["plan"]["id"]

    confirmed = orchestrator.confirm_plan(user, session["id"], plan_id, approved=True)
    assert confirmed["status"] == "executing"
    assert confirmed["job_id"]

    with app.state.session_factory() as db:
        plan = db.get(PlanRecord, plan_id)
        assert plan is not None and plan.status == "succeeded"
        traces = db.scalars(
            select(TraceEntry).where(TraceEntry.plan_id == plan_id).order_by(TraceEntry.sequence)
        ).all()
        assert [entry.step_type for entry in traces] == ["filter", "group_agg", "sort"]
        assert all(entry.status == "succeeded" for entry in traces)
        # filter/sort 只存行数，不存原始数据行
        assert traces[0].output_summary.get("rows") == []
        assert traces[1].output_summary.get("rows")
        chat = db.get(ChatSession, session["id"])
        assert {"column": "月份", "op": "eq", "value": "2026-04"} in (chat.filters or [])

    events = app.state.event_bus.replay(session["id"])
    event_types = [event["type"] for event in events]
    assert "plan_ready" in event_types
    assert "step_started" in event_types
    assert "result" in event_types
    assert "charts" in event_types
    assert event_types[-1] == "done"
    done = events[-1]
    assert done["data"]["status"] == "succeeded"

    from app.models.entities import ChatMessage

    with app.state.session_factory() as db:
        messages = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session["id"], ChatMessage.role == "assistant")
            .order_by(ChatMessage.created_at)
        ).all()
        assert messages
        assert "电商" in messages[-1].content


def test_result_cache_is_used_for_identical_plan(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    first = orchestrator.on_user_message(user, session["id"], "上月各渠道收入占比")
    orchestrator.confirm_plan(user, session["id"], first["plan"]["id"], approved=True)

    second = orchestrator.on_user_message(user, session["id"], "上月各渠道收入占比")
    orchestrator.confirm_plan(user, session["id"], second["plan"]["id"], approved=True)

    with app.state.session_factory() as db:
        traces = db.scalars(
            select(TraceEntry)
            .where(TraceEntry.plan_id == second["plan"]["id"])
            .order_by(TraceEntry.sequence)
        ).all()
        assert traces
        assert all(entry.cached for entry in traces)


def test_preview_disabled_executes_immediately(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    orchestrator.update_session(user, session["id"], preview_enabled=False)
    result = orchestrator.on_user_message(user, session["id"], "各区域收入")
    assert result["plan"] is None
    assert result["job_id"]

    with app.state.session_factory() as db:
        plan = db.get(PlanRecord, _plan_id_for_job(db, result["job_id"]))
        assert plan is not None and plan.status == "succeeded"


def _plan_id_for_job(db, job_id: str) -> str:
    from app.models.entities import Job

    job = db.get(Job, job_id)
    assert job is not None
    return str(job.payload["plan_id"])


def test_cancel_plan_records_no_trace(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "各区域收入")
    cancelled = orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=False)
    assert cancelled["status"] == "cancelled"
    with app.state.session_factory() as db:
        plan = db.get(PlanRecord, result["plan"]["id"])
        assert plan.status == "cancelled"
        assert db.scalars(select(TraceEntry).where(TraceEntry.plan_id == plan.id)).all() == []


def test_confirm_rejects_invalid_modified_steps(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "各区域收入")
    with pytest.raises(PlanValidationError):
        orchestrator.confirm_plan(
            user,
            session["id"],
            result["plan"]["id"],
            approved=True,
            steps=[
                {
                    "id": "step_1",
                    "type": "group_agg",
                    "dimensions": ["幻觉维度"],
                    "metrics": [{"column": "收入", "function": "sum"}],
                }
            ],
        )
    with app.state.session_factory() as db:
        assert db.get(PlanRecord, result["plan"]["id"]).status == "pending_confirmation"


def test_confirm_twice_raises_conflict(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "各区域收入")
    orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=True)
    with pytest.raises(ConflictError):
        orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=True)


def test_session_is_isolated_between_users(app, sales_dataset, other_user) -> None:
    orchestrator, _owner_user, session = _create_session(app, sales_dataset)
    other = _other(app)
    with pytest.raises(SessionNotFoundError):
        orchestrator.on_user_message(other, session["id"], "各区域收入")
    with pytest.raises(SessionNotFoundError):
        orchestrator.session_payload(other, session["id"])


def test_llm_plan_validation_failure_is_repaired_once(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    invalid = {
        "table": "销售明细",
        "intent": "query",
        "steps": [
            {
                "id": "step_1",
                "type": "group_agg",
                "dimensions": ["渠道"],
                "metrics": [{"column": "幻觉收入", "function": "sum"}],
            }
        ],
    }
    valid = {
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
    fake = FakeLLMProvider(responses=[invalid, valid])
    orchestrator.llm = fake
    result = orchestrator.on_user_message(user, session["id"], "各渠道收入")
    assert result["degraded"] is False
    assert len(fake.calls) == 2
    repair_text = fake.calls[1]["messages"][-1]["content"]
    assert "未通过校验" in repair_text
    assert "幻觉收入" in repair_text


def test_llm_invalid_twice_degrades_to_template(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    invalid = {
        "table": "销售明细",
        "steps": [
            {
                "id": "step_1",
                "type": "group_agg",
                "dimensions": ["渠道"],
                "metrics": [{"column": "幻觉收入", "function": "sum"}],
            }
        ],
    }
    fake = FakeLLMProvider(responses=[invalid, invalid])
    orchestrator.llm = fake
    result = orchestrator.on_user_message(user, session["id"], "各渠道收入")
    assert len(fake.calls) == 2  # 一次修订重试
    assert result["degraded"] is True
    assert result["plan"] is not None
    assert "规则模板" in " ".join(result["notes"])


def test_llm_outage_degrades_to_template(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    orchestrator.llm = FakeLLMProvider(responses=[LLMError("upstream down", retryable=True)])
    result = orchestrator.on_user_message(user, session["id"], "上月各渠道收入占比")
    assert result["degraded"] is True
    assert result["plan"] is not None
    assert "规则模板" in " ".join(result["notes"])
    assert [step["type"] for step in result["plan"]["steps"]] == ["filter", "group_agg", "sort"]


def test_insight_plan_forces_preview_even_when_disabled(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    orchestrator.update_session(user, session["id"], preview_enabled=False)
    result = orchestrator.on_user_message(user, session["id"], "为什么收入下降了")
    assert result["plan"] is not None
    assert result["plan"]["status"] == "pending_confirmation"
    assert result["job_id"] is None


def test_raw_filter_rows_never_enter_llm_context(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    # 无 responses → 计划生成失败并降级模板；texts 用于结论合成
    fake = FakeLLMProvider(texts=["按渠道汇总完成。"])
    orchestrator.llm = fake
    result = orchestrator.on_user_message(user, session["id"], "上月各渠道收入占比")
    orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=True)

    assert fake.text_calls, "LLM 结论合成应被调用"
    context = "\n".join(message["content"] for message in fake.text_calls[0])
    # filter 步骤的明细列（区域/产品）绝不能进入 LLM 上下文；聚合结果（渠道）可以
    assert "华南" not in context
    assert "产品B" not in context
    assert "电商" in context


def test_message_budget_rejects_empty_text(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    with pytest.raises(Exception) as excinfo:
        orchestrator.on_user_message(user, session["id"], "   ")
    assert "不能为空" in str(excinfo.value)


def test_job_status_machine_is_persisted(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "各区域收入")
    confirmed = orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=True)
    from app.models.entities import Job

    with app.state.session_factory() as db:
        job = db.get(Job, confirmed["job_id"])
        assert job is not None
        assert job.status == "succeeded"
        assert job.payload["plan_id"] == result["plan"]["id"]


def test_interrupted_jobs_are_marked_failed_on_restart(app, sales_dataset) -> None:
    _orchestrator_instance, _user, session = _create_session(app, sales_dataset)
    from app.main import _recover_interrupted_jobs
    from app.models.entities import Job

    with app.state.session_factory() as db:
        stale_plan = PlanRecord(
            session_id=session["id"],
            status="running",
            plan={"table": "t", "steps": [{"id": "s1", "type": "limit", "n": 1}]},
            compiled_sql=[],
        )
        db.add(stale_plan)
        db.flush()
        stale_job = Job(
            session_id=session["id"],
            dataset_id=sales_dataset["id"],
            kind="plan.execute",
            status="running",
            payload={"plan_id": stale_plan.id},
        )
        db.add(stale_job)
        db.commit()
        plan_id, job_id = stale_plan.id, stale_job.id

    _recover_interrupted_jobs(app.state.session_factory)
    with app.state.session_factory() as db:
        assert db.get(Job, job_id).status == "failed"
        assert db.get(PlanRecord, plan_id).status == "failed"


def test_session_payload_lists_messages(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    orchestrator.on_user_message(user, session["id"], "各区域收入")
    payload = orchestrator.session_payload(user, session["id"])
    roles = [message["role"] for message in payload["messages"]]
    assert roles == ["user", "assistant"]
    assert payload["dataset_version"] == sales_dataset["version"]


# ---------------------------------------------------------------------------
# P2：洞察锚点 / 多轮下钻 / 引导式模板
# ---------------------------------------------------------------------------


def test_insight_plan_emits_attribution_insights_and_waterfall(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "为什么收入下降了")
    assert result["plan"] is not None
    plan_id = result["plan"]["id"]
    orchestrator.confirm_plan(user, session["id"], plan_id, approved=True)

    events = app.state.event_bus.replay(session["id"])
    done = events[-1]
    assert done["type"] == "done" and done["data"]["status"] == "succeeded"
    insights = done["data"]["insights"]
    assert insights["attribution"]["dimension_ranking"]
    assert insights["attribution"]["recommended_dimension"] in {"区域", "渠道", "产品"}
    assert done["data"]["suggestions"]
    charts = [event["data"]["chart"] for event in events if event["type"] == "charts"]
    assert charts and charts[-1]["type"] == "waterfall"

    with app.state.session_factory() as db:
        from app.models.entities import ChatMessage

        answer = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session["id"], ChatMessage.role == "assistant")
            .order_by(ChatMessage.created_at.desc())
        ).first()
        assert answer is not None
        assert "维度重要性排序" in answer.content


def test_multi_turn_drilldown_inherits_session_filters(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    first = orchestrator.on_user_message(user, session["id"], "为什么华东收入降了")
    first_types = [step["type"] for step in first["plan"]["steps"]]
    assert first_types[:3] == ["filter", "anomaly_detect", "attribute"]
    assert first["plan"]["steps"][0]["sql"]
    orchestrator.confirm_plan(user, session["id"], first["plan"]["id"], approved=True)

    second = orchestrator.on_user_message(user, session["id"], "渠道B里什么产品掉的")
    steps = second["plan"]["steps"]
    assert [step["type"] for step in steps] == ["filter", "attribute"]
    assert "区域" in steps[0]["summary"] and "华东" in steps[0]["summary"]
    assert "产品" in steps[1]["summary"]
    orchestrator.confirm_plan(user, session["id"], second["plan"]["id"], approved=True)
    events = app.state.event_bus.replay(session["id"])
    assert events[-1]["data"]["status"] == "succeeded"


def test_guided_templates_report_mode_and_execute_without_llm(app, sales_dataset) -> None:
    orchestrator, user, session = _create_session(app, sales_dataset)
    payload = orchestrator.list_templates(user, session["id"])
    assert payload["mode"] == "guided"
    assert payload["llm_available"] is False
    template_ids = {template["id"] for template in payload["templates"]}
    assert {
        "overview_total",
        "by_dimension",
        "period_compare",
        "anomaly_attribution",
    } <= template_ids

    run = orchestrator.run_template(user, session["id"], "period_compare")
    assert run["template_id"] == "period_compare"
    assert run["plan"] is not None
    orchestrator.confirm_plan(user, session["id"], run["plan"]["id"], approved=True)
    events = app.state.event_bus.replay(session["id"])
    assert events[-1]["type"] == "done"
    assert events[-1]["data"]["status"] == "succeeded"


def test_unknown_guided_template_is_rejected(app, sales_dataset) -> None:
    from app.errors import PlanGenerationError

    orchestrator, user, session = _create_session(app, sales_dataset)
    with pytest.raises(PlanGenerationError):
        orchestrator.run_template(user, session["id"], "drop_table")


def test_single_period_file_degrades_to_cross_section_with_explicit_note(
    app, single_period_dataset
) -> None:
    orchestrator, user, session = _create_session(app, single_period_dataset)
    result = orchestrator.on_user_message(user, session["id"], "为什么收入下降了")
    assert result["degraded"] is True
    assert any("截面" in note for note in result["notes"])
    assert [step["type"] for step in result["plan"]["steps"]] == ["group_agg", "sort"]
    orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=True)

    events = app.state.event_bus.replay(session["id"])
    assert events[-1]["data"]["status"] == "succeeded"
    with app.state.session_factory() as db:
        from app.models.entities import ChatMessage

        answer = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session["id"], ChatMessage.role == "assistant")
            .order_by(ChatMessage.created_at.desc())
        ).first()
        assert answer is not None
        assert "缺少历史周期" in answer.content
        assert "截面分布分析" in answer.content


def test_anomaly_only_plan_describes_anomaly_not_compare(app, sales_dataset) -> None:
    """异动结果含 change_rate 列，但结论必须是异动摘要而不是「当期（None）—。」。"""
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "为什么收入下降了")
    steps = [
        {
            "id": "step_1",
            "type": "anomaly_detect",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "method": "ratio",
            "aggregation": "sum",
        }
    ]
    orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=True, steps=steps)
    with app.state.session_factory() as db:
        from app.models.entities import ChatMessage

        answer = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session["id"], ChatMessage.role == "assistant")
            .order_by(ChatMessage.created_at.desc())
        ).first()
        assert answer is not None
        assert "当期（None）" not in answer.content
        assert "最近周期" in answer.content
        assert "异动" in answer.content


def test_multi_turn_metric_context_is_inherited(app, sales_dataset) -> None:
    """回归高 2：第二轮未点名指标时沿用第一轮指标，不静默换成收入。"""
    orchestrator, user, session = _create_session(app, sales_dataset)
    first = orchestrator.on_user_message(user, session["id"], "为什么华东订单数降了")
    with app.state.session_factory() as db:
        first_plan = db.get(PlanRecord, first["plan"]["id"])
        attribute = next(step for step in first_plan.plan["steps"] if step["type"] == "attribute")
        assert attribute["metric"] == "订单数"
    orchestrator.confirm_plan(user, session["id"], first["plan"]["id"], approved=True)
    with app.state.session_factory() as db:
        assert db.get(ChatSession, session["id"]).metric_context == "订单数"

    second = orchestrator.on_user_message(user, session["id"], "渠道里什么产品掉的")
    with app.state.session_factory() as db:
        second_plan = db.get(PlanRecord, second["plan"]["id"])
        attribute = next(step for step in second_plan.plan["steps"] if step["type"] == "attribute")
        assert attribute["metric"] == "订单数"
    orchestrator.confirm_plan(user, session["id"], second["plan"]["id"], approved=True)
    assert app.state.event_bus.replay(session["id"])[-1]["data"]["status"] == "succeeded"


def test_multi_turn_change_question_keeps_metric_context(app, sales_dataset) -> None:
    """回归高 2 残留：Turn1 订单数 → Turn2「为什么降了」仍按订单数归因。"""
    orchestrator, user, session = _create_session(app, sales_dataset)
    first = orchestrator.on_user_message(user, session["id"], "上月各区域订单数")
    orchestrator.confirm_plan(user, session["id"], first["plan"]["id"], approved=True)
    with app.state.session_factory() as db:
        assert db.get(ChatSession, session["id"]).metric_context == "订单数"

    second = orchestrator.on_user_message(user, session["id"], "为什么降了")
    with app.state.session_factory() as db:
        record = db.get(PlanRecord, second["plan"]["id"])
        attribute = next(step for step in record.plan["steps"] if step["type"] == "attribute")
        assert attribute["metric"] == "订单数"
    orchestrator.confirm_plan(user, session["id"], second["plan"]["id"], approved=True)
    assert app.state.event_bus.replay(session["id"])[-1]["data"]["status"] == "succeeded"


def test_count_question_after_metric_context_uses_count(app, sales_dataset) -> None:
    """回归中 1：Turn1 收入 → Turn2「有多少条记录」应按行数回答，而不是收入合计。"""
    orchestrator, user, session = _create_session(app, sales_dataset)
    first = orchestrator.on_user_message(user, session["id"], "上月各区域收入")
    orchestrator.confirm_plan(user, session["id"], first["plan"]["id"], approved=True)

    second = orchestrator.on_user_message(user, session["id"], "上月各区域有多少条记录")
    with app.state.session_factory() as db:
        record = db.get(PlanRecord, second["plan"]["id"])
        group = next(step for step in record.plan["steps"] if step["type"] == "group_agg")
        assert group["metrics"][0]["function"] == "count"
        assert group["metrics"][0]["column"] is None
    orchestrator.confirm_plan(user, session["id"], second["plan"]["id"], approved=True)
    assert app.state.event_bus.replay(session["id"])[-1]["data"]["status"] == "succeeded"


def test_change_question_drops_inherited_time_filter(app, sales_dataset) -> None:
    """回归高 3：「上月各区域收入 → 其中各区域为什么变化」不得继承月份筛选。"""
    orchestrator, user, session = _create_session(app, sales_dataset)
    first = orchestrator.on_user_message(user, session["id"], "上月各区域收入")
    orchestrator.confirm_plan(user, session["id"], first["plan"]["id"], approved=True)
    with app.state.session_factory() as db:
        assert {"column": "月份", "op": "eq", "value": "2026-04"} in (
            db.get(ChatSession, session["id"]).filters or []
        )

    second = orchestrator.on_user_message(user, session["id"], "其中各区域为什么变化")
    plan = second["plan"]
    assert plan is not None
    with app.state.session_factory() as db:
        record = db.get(PlanRecord, plan["id"])
        filters = [step["condition"] for step in record.plan["steps"] if step["type"] == "filter"]
        assert all(condition["column"] != "月份" for condition in filters)
        assert "anomaly_detect" in [step["type"] for step in record.plan["steps"]]
        assert "attribute" in [step["type"] for step in record.plan["steps"]]
    orchestrator.confirm_plan(user, session["id"], plan["id"], approved=True)
    assert app.state.event_bus.replay(session["id"])[-1]["data"]["status"] == "succeeded"


def test_describe_table_uses_true_total_rows_and_sql_aggregate() -> None:
    """回归高 4：>50 组时结论用真实行数与 SQL 全量合计，而不是展示行之和。"""
    from app.domain.execution.plan import parse_plan
    from app.domain.interfaces import ExecutionStepResult
    from app.domain.orchestrator.service import _describe_table

    plan = parse_plan(
        {
            "table": "销售明细",
            "steps": [
                {
                    "id": "step_1",
                    "type": "group_agg",
                    "dimensions": ["区域", "渠道", "产品"],
                    "metrics": [{"column": "收入", "function": "sum"}],
                }
            ],
        }
    )
    rows = [
        {"区域": f"区域{index}", "渠道": "电商", "产品": "产品A", "收入_sum": 1000.0}
        for index in range(8)
    ]
    result = ExecutionStepResult(
        step_id="step_3",
        sql="",
        rows=rows,
        row_count=144,
        truncated=True,
        duration_ms=1,
        columns=["区域", "渠道", "产品", "收入_sum"],
        step_type="sort",
        total_rows=144,
        aggregates={"收入_sum": 605_476.95},
    )
    text = _describe_table("上月各区域各渠道各产品收入", result, plan)
    assert "共 144 行" in text
    assert "605,476.95" in text  # 全量合计
    assert "205,423.95" not in text  # 前 50 行之和的错误合计


def test_waterfall_bars_reconcile_with_total(app, sales_dataset) -> None:
    """回归高 5：瀑布图柱累计与「合计」柱一致（含「其他」合并桶）。"""
    from app.domain.interfaces import ExecutionStepResult
    from app.domain.presentation import PresentationServiceImpl

    rows = [
        {
            "dimension": "区域",
            "member": f"区域{index}",
            "current_value": 0,
            "previous_value": 0,
            "delta": delta,
            "contribution": 0,
            "dimension_delta": 60.0,
            "dimension_gross": 260.0,
        }
        for index, delta in enumerate([100.0, -60.0, 40.0, -30.0, 20.0, -10.0])
    ]
    result = ExecutionStepResult(
        step_id="step_1",
        sql="",
        rows=rows,
        row_count=len(rows),
        truncated=False,
        duration_ms=1,
        columns=list(rows[0]),
        step_type="attribute",
    )
    chart = PresentationServiceImpl().to_chart_spec(result)
    option = chart["option"]
    categories = option["xAxis"]["data"]
    series = {item["name"]: item["data"] for item in option["series"]}
    assert categories[-1] == "合计"
    signed = 0.0
    for index in range(len(categories) - 1):
        positive = series["增加"][index]
        negative = series["减少"][index]
        if positive != "-":
            signed += positive
        if negative != "-":
            signed -= negative
    assert signed == pytest.approx(60.0)  # 柱累计 == 合计柱


def test_export_only_plan_reports_exported_rows_and_share_hides_detail(app, sales_dataset) -> None:
    """S2 取数计划不能回答「结果为空」；分享回放/轨迹不得暴露取数原始明细。"""
    orchestrator, user, session = _create_session(app, sales_dataset)
    result = orchestrator.on_user_message(user, session["id"], "导出华东区域明细")
    steps = [
        {
            "id": "step_1",
            "type": "filter",
            "condition": {"column": "区域", "op": "eq", "value": "华东"},
        },
        {
            "id": "step_2",
            "type": "export",
            "columns": ["月份", "区域", "收入"],
            "filters": [],
            "limit": 1000,
        },
    ]
    orchestrator.confirm_plan(user, session["id"], result["plan"]["id"], approved=True, steps=steps)
    with app.state.session_factory() as db:
        from app.models.entities import ChatMessage

        answer = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session["id"], ChatMessage.role == "assistant")
            .order_by(ChatMessage.created_at.desc())
        ).first()
        assert answer is not None
        assert "已生成取数结果" in answer.content
        assert "结果为空" not in answer.content

    share = orchestrator.create_share(user, session["id"])
    payload = orchestrator.share_payload(share["token"])
    export_results = [
        item for item in payload["replay"]["results"] if item["step_type"] == "export"
    ]
    assert export_results
    assert all(item["rows"] == [] for item in export_results)
    export_traces = [item for item in payload["trace"] if item["step_type"] == "export"]
    assert export_traces
    assert all(item["output_summary"]["rows"] == [] for item in export_traces)
    # 计划与 SQL 仍可审计（只移除原始数据行，不移除轨迹元数据）
    assert all(item["sql"] for item in export_traces)


def test_describe_table_does_not_sum_averages_or_ratios() -> None:
    """M5：均值/比率指标不展示可加「合计」，口径说明不可加总。"""
    from app.domain.execution.plan import parse_plan
    from app.domain.interfaces import ExecutionStepResult
    from app.domain.orchestrator.service import _describe_table

    def _plan(column: str, function: str):
        return parse_plan(
            {
                "table": "销售明细",
                "steps": [
                    {
                        "id": "step_1",
                        "type": "group_agg",
                        "dimensions": ["区域"],
                        "metrics": [{"column": column, "function": function}],
                    }
                ],
            }
        )

    rows = [
        {"区域": "华东", "单价_avg": 100.0, "利润率_avg": 0.12},
        {"区域": "华南", "单价_avg": 100.0, "利润率_avg": 0.06},
    ]
    result = ExecutionStepResult(
        step_id="step_1",
        sql="",
        rows=rows,
        row_count=2,
        truncated=False,
        duration_ms=1,
        columns=["区域", "单价_avg", "利润率_avg"],
        step_type="group_agg",
    )

    price_text = _describe_table("各区域单价", result, _plan("单价", "avg"))
    assert "合计" not in price_text
    assert "不可加总" in price_text

    ratio_text = _describe_table("各区域利润率", result, _plan("利润率", "avg"))
    assert "合计" not in ratio_text
    assert "不可加总" in ratio_text

    # 可加指标仍然给出合计（口径不回归）
    additive_rows = [{"区域": "华东", "收入_sum": 100.0}, {"区域": "华南", "收入_sum": 200.0}]
    additive = ExecutionStepResult(
        step_id="step_1",
        sql="",
        rows=additive_rows,
        row_count=2,
        truncated=False,
        duration_ms=1,
        columns=["区域", "收入_sum"],
        step_type="group_agg",
    )
    revenue_text = _describe_table("各区域收入", additive, _plan("收入", "sum"))
    assert "合计 300" in revenue_text


def test_llm_plan_missing_absolute_month_falls_back_to_deterministic_filter(
    app, sales_dataset
) -> None:
    """B2 兜底：LLM 计划漏掉点名年月时回退规则模板，绝不静默聚合全量。"""
    orchestrator, user, session = _create_session(app, sales_dataset)
    orchestrator.llm = FakeLLMProvider(
        responses=[
            {
                "table": "销售明细",
                "intent": "query",
                "rationale": "按区域汇总收入",
                "steps": [
                    {
                        "id": "step_1",
                        "type": "group_agg",
                        "dimensions": ["区域"],
                        "metrics": [{"column": "收入", "function": "sum"}],
                    }
                ],
            }
        ]
    )
    result = orchestrator.on_user_message(user, session["id"], "2026-02各区域收入")
    assert result["plan"] is not None
    with app.state.session_factory() as db:
        record = db.get(PlanRecord, result["plan"]["id"])
    assert record is not None
    filters = [step for step in record.plan["steps"] if step["type"] == "filter"]
    assert filters
    assert filters[0]["condition"] == {"column": "月份", "op": "eq", "value": "2026-02"}
    assert any("规则模板" in note for note in result["notes"])
