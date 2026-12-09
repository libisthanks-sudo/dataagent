"""引导式模板计划器：无 LLM 时的确定性问数路径。"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.domain.execution import AnalysisPlan
from app.domain.execution.profile import build_dataset_profile
from app.domain.orchestrator.templates import TemplatePlanner
from app.errors import PlanGenerationError
from tests.execution_helpers import sales_profile_dict


def _planner() -> TemplatePlanner:
    return TemplatePlanner(Settings(database_url="sqlite:///:memory:"))


def _build(question: str, filters: list | None = None) -> AnalysisPlan:
    dataset = build_dataset_profile(sales_profile_dict())
    return _planner().build(question, dataset, filters).plan


def test_golden_path_last_month_channel_share() -> None:
    plan = _build("上月各渠道收入占比")
    assert [step.type for step in plan.steps] == ["filter", "group_agg", "sort"]
    filters = plan.steps[0]
    assert filters.condition.column == "月份"
    assert filters.condition.value == "2026-04"  # 画像 max 周期
    group = plan.steps[1]
    assert group.dimensions == ["渠道"]
    assert group.metrics[0].column == "收入"
    assert group.metrics[0].function == "sum"
    assert plan.steps[2].column == "收入_sum"
    assert plan.intent == "query"


def test_revenue_by_region_without_time_filter() -> None:
    plan = _build("各区域收入")
    assert [step.type for step in plan.steps] == ["group_agg", "sort"]
    assert plan.steps[0].dimensions == ["区域"]


def test_total_revenue_single_aggregate() -> None:
    plan = _build("总收入是多少")
    assert [step.type for step in plan.steps] == ["group_agg"]
    assert plan.steps[0].dimensions == []
    assert plan.steps[0].metrics[0].column == "收入"


def test_count_question_uses_count_star() -> None:
    plan = _build("一共有多少行")
    group = plan.steps[-1]
    assert group.metrics[0].function == "count"
    assert group.metrics[0].column is None


def test_compare_intent() -> None:
    plan = _build("收入环比怎么样")
    assert plan.intent == "compare"
    assert plan.steps[-1].type == "compare_period"


def test_insight_intent_builds_anomaly_and_attribute() -> None:
    plan = _build("为什么3月收入下降了")
    assert plan.intent == "attribution"
    types = [step.type for step in plan.steps]
    assert types[:2] == ["anomaly_detect", "attribute"]
    attribute = plan.steps[1]
    assert attribute.dimensions  # 至少一个候选维度
    assert attribute.top_k == 5


def test_insight_without_time_column_raises() -> None:
    profile = sales_profile_dict()
    profile["tables"][0]["columns"] = [
        column for column in profile["tables"][0]["columns"] if column["name"] != "月份"
    ]
    dataset = build_dataset_profile(profile)
    with pytest.raises(PlanGenerationError):
        _planner().build("为什么收入下降了", dataset)


def test_top_n_parsing() -> None:
    plan = _build("收入前3的渠道")
    assert [step.type for step in plan.steps][-1] == "top_n"
    assert plan.steps[-1].n == 3


def test_inherited_filters_applied_for_drilldown_wording() -> None:
    plan = _build(
        "其中各渠道的收入",
        filters=[{"column": "月份", "op": "eq", "value": "2026-04"}],
    )
    assert plan.steps[0].type == "filter"
    assert plan.steps[0].condition.column == "月份"
    assert plan.intent == "drilldown"


def test_template_plan_is_always_valid() -> None:
    from app.domain.execution import ExecutionServiceImpl

    service = ExecutionServiceImpl(Settings(database_url="sqlite:///:memory:"))
    dataset_dict = sales_profile_dict()
    for question in ("上月各渠道收入占比", "各区域收入", "总收入", "收入环比", "为什么收入下降了"):
        plan = _build(question)
        service.validate(plan.model_dump(mode="json"), dataset_dict)
