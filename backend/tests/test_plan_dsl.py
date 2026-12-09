"""分析计划 DSL：结构解析、白名单、哈希与步骤摘要。"""

from __future__ import annotations

import pytest

from app.domain.execution.plan import (
    AnalysisPlan,
    parse_plan,
    plan_hash,
    plan_preview,
    plan_summary,
    step_summary,
)
from app.errors import PlanValidationError


def _plan(steps: list[dict]) -> dict:
    return {"table": "销售明细", "intent": "query", "steps": steps}


def test_parse_valid_plan_and_summary() -> None:
    plan = parse_plan(
        _plan(
            [
                {
                    "id": "step_1",
                    "type": "filter",
                    "condition": {"column": "月份", "op": "eq", "value": "2026-04"},
                },
                {
                    "id": "step_2",
                    "type": "group_agg",
                    "dimensions": ["渠道"],
                    "metrics": [{"column": "收入", "function": "sum"}],
                },
            ]
        )
    )
    assert isinstance(plan, AnalysisPlan)
    assert plan.steps[0].type == "filter"
    assert step_summary(plan.steps[0]) == "筛选「月份」= 2026-04"
    assert "group_agg" not in plan_summary(plan)
    assert "按「渠道」分组汇总" in plan_summary(plan)


def test_unknown_step_type_is_rejected() -> None:
    with pytest.raises(PlanValidationError) as excinfo:
        parse_plan(_plan([{"id": "s1", "type": "run_sql", "sql": "DROP TABLE x"}]))
    assert excinfo.value.errors[0]["code"] == "INVALID_PLAN_STRUCTURE"


def test_extra_step_fields_are_rejected() -> None:
    with pytest.raises(PlanValidationError):
        parse_plan(
            _plan(
                [
                    {
                        "id": "s1",
                        "type": "limit",
                        "n": 10,
                        "sql": "SELECT 1",  # 白名单外字段：不允许模型夹带 SQL
                    }
                ]
            )
        )


def test_missing_required_params_are_rejected() -> None:
    with pytest.raises(PlanValidationError):
        parse_plan(_plan([{"id": "s1", "type": "group_agg", "dimensions": ["渠道"]}]))


def test_empty_steps_rejected() -> None:
    with pytest.raises(PlanValidationError):
        parse_plan({"table": "t", "steps": []})


def test_plan_hash_is_stable_and_discriminating() -> None:
    left = parse_plan(_plan([{"id": "s1", "type": "limit", "n": 10}]))
    right = parse_plan(_plan([{"id": "s1", "type": "limit", "n": 10}]))
    other = parse_plan(_plan([{"id": "s1", "type": "limit", "n": 20}]))
    assert plan_hash(left) == plan_hash(right)
    assert plan_hash(left) != plan_hash(other)


def test_plan_preview_includes_sql_when_available() -> None:
    plan = parse_plan(_plan([{"id": "s1", "type": "limit", "n": 5}]))
    preview = plan_preview(plan, ["WITH step_1 AS (SELECT * FROM t) SELECT * FROM step_1"])
    assert preview["steps"][0]["summary"] == "最多返回 5 行"
    assert "WITH step_1" in preview["steps"][0]["sql"]


def test_all_whitelist_step_types_parse() -> None:
    plan = parse_plan(
        _plan(
            [
                {
                    "id": "s1",
                    "type": "filter",
                    "condition": {"column": "区域", "op": "in", "value": ["华东"]},
                },
                {
                    "id": "s2",
                    "type": "group_agg",
                    "dimensions": ["渠道"],
                    "metrics": [{"column": "收入"}],
                },
                {
                    "id": "s3",
                    "type": "compare_period",
                    "metric": "收入",
                    "time_column": "月份",
                },
                {
                    "id": "s4",
                    "type": "anomaly_detect",
                    "metric": "收入",
                    "time_column": "月份",
                },
                {
                    "id": "s5",
                    "type": "attribute",
                    "metric": "收入",
                    "time_column": "月份",
                    "dimensions": ["区域"],
                },
                {"id": "s6", "type": "drilldown", "dimensions": ["产品"], "metric": "收入"},
                {"id": "s7", "type": "sort", "column": "收入_sum"},
                {"id": "s8", "type": "top_n", "column": "收入_sum", "n": 5},
                {"id": "s9", "type": "limit", "n": 10},
                {"id": "s10", "type": "export", "columns": ["月份", "收入"]},
            ]
        )
    )
    assert [step.type for step in plan.steps] == [
        "filter",
        "group_agg",
        "compare_period",
        "anomaly_detect",
        "attribute",
        "drilldown",
        "sort",
        "top_n",
        "limit",
        "export",
    ]
