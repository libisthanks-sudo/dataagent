"""计划步骤的输入/输出列追踪。

校验器与编译器共用同一套「当前结果列」推导，保证 ``sort`` / ``top_n``
引用的列确实存在于上游输出中（而不是只存在于原始表）。
"""

from __future__ import annotations

from typing import Any

from app.domain.execution.plan import (
    AnomalyDetectStep,
    AttributeStep,
    ComparePeriodStep,
    DrilldownStep,
    ExportStep,
    FilterStep,
    GroupAggStep,
    LimitStep,
    MetricSpec,
    SortStep,
    TopNStep,
)

COMPARE_OUTPUT_COLUMNS = [
    "current_period",
    "current_value",
    "previous_period",
    "previous_value",
    "delta",
    "change_rate",
]
ANOMALY_OUTPUT_COLUMNS = [
    "period",
    "value",
    "previous_value",
    "delta",
    "change_rate",
    "zscore",
    "mad_score",
    "period_count",
    "is_significant",
    "is_anomaly",
]
ATTRIBUTE_OUTPUT_COLUMNS = [
    "dimension",
    "member",
    "current_value",
    "previous_value",
    "delta",
    "contribution",
    "dimension_delta",
    "dimension_gross",
]


def metric_alias(metric: MetricSpec) -> str:
    """确定性指标别名：显式 alias 优先，否则 ``列_函数``。"""
    if metric.alias:
        return metric.alias
    if metric.function == "count" and not metric.column:
        return "行数"
    if metric.column is None:
        return metric.function
    return f"{metric.column}_{metric.function}"


def drilldown_alias(metric: str | None, aggregation: str) -> str:
    if metric is None:
        return "行数"
    return f"{metric}_{aggregation}"


def advance_schema(step: Any, current: list[str]) -> list[str]:
    """返回该步骤执行后的结果列名列表。"""
    if isinstance(step, FilterStep | SortStep | TopNStep | LimitStep):
        return list(current)
    if isinstance(step, GroupAggStep):
        aliases = [metric_alias(metric) for metric in step.metrics]
        return [*step.dimensions, *aliases]
    if isinstance(step, ComparePeriodStep):
        return list(COMPARE_OUTPUT_COLUMNS)
    if isinstance(step, AnomalyDetectStep):
        return list(ANOMALY_OUTPUT_COLUMNS)
    if isinstance(step, AttributeStep):
        return list(ATTRIBUTE_OUTPUT_COLUMNS)
    if isinstance(step, DrilldownStep):
        return [*step.dimensions, drilldown_alias(step.metric, step.aggregation)]
    if isinstance(step, ExportStep):
        return list(step.columns)
    return list(current)


__all__ = [
    "ANOMALY_OUTPUT_COLUMNS",
    "ATTRIBUTE_OUTPUT_COLUMNS",
    "COMPARE_OUTPUT_COLUMNS",
    "advance_schema",
    "drilldown_alias",
    "metric_alias",
]
