"""分析计划 DSL（架构文档 2.3）。

LLM **只**生成本文件定义的结构化计划，绝不直接生成 SQL；计划随后由
``validator`` 对照列画像校验、由 ``compiler`` 确定性编译为 DuckDB SQL。

步骤类型是白名单（v1）：filter / group_agg / compare_period /
anomaly_detect / attribute / drilldown / sort / top_n / limit / export。
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.errors import PlanValidationError

StepType = Literal[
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

AggFunction = Literal["sum", "avg", "count", "max", "min", "distinct"]
Granularity = Literal["day", "week", "month", "quarter", "year"]
PlanIntent = Literal["query", "compare", "anomaly", "attribution", "drilldown", "export"]


class _StepBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    type: str
    summary: str | None = Field(default=None, max_length=500)


class FilterCondition(BaseModel):
    """行筛选条件。``value`` 结构由 op 决定：in 为数组，between 为两元素数组。"""

    model_config = ConfigDict(extra="forbid")

    column: str = Field(min_length=1, max_length=255)
    op: Literal["in", "eq", "gt", "lt", "between"]
    value: Any = None


class FilterStep(_StepBase):
    type: Literal["filter"]
    condition: FilterCondition


class MetricSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: str | None = Field(default=None, max_length=255)
    function: AggFunction = "sum"
    alias: str | None = Field(default=None, max_length=255)


class GroupAggStep(_StepBase):
    type: Literal["group_agg"]
    dimensions: list[str] = Field(default_factory=list, max_length=10)
    metrics: list[MetricSpec] = Field(min_length=1, max_length=10)


class ComparePeriodStep(_StepBase):
    type: Literal["compare_period"]
    metric: str
    time_column: str
    granularity: Granularity = "month"
    aggregation: AggFunction = "sum"
    current: str | None = None
    previous: str | None = None


class AnomalyDetectStep(_StepBase):
    type: Literal["anomaly_detect"]
    metric: str
    time_column: str
    granularity: Granularity = "month"
    # None = 按 method 使用服务端默认阈值（ratio 5% / zscore 2σ / MAD 3.5）
    threshold: float | None = Field(default=None, ge=0, le=100)
    method: Literal["ratio", "zscore", "mad"] = "ratio"
    aggregation: AggFunction = "sum"


class AttributeStep(_StepBase):
    type: Literal["attribute"]
    metric: str
    time_column: str
    granularity: Granularity = "month"
    dimensions: list[str] = Field(min_length=1, max_length=8)
    top_k: int = Field(default=5, ge=1, le=50)
    aggregation: Literal["sum", "count"] = "sum"
    current: str | None = None
    previous: str | None = None


class DrilldownStep(_StepBase):
    type: Literal["drilldown"]
    dimensions: list[str] = Field(min_length=1, max_length=10)
    metric: str | None = None
    aggregation: AggFunction = "sum"
    filters: list[FilterCondition] = Field(default_factory=list, max_length=10)
    top_k: int | None = Field(default=None, ge=1, le=1000)


class SortStep(_StepBase):
    type: Literal["sort"]
    column: str | None = None
    direction: Literal["asc", "desc"] = "desc"


class TopNStep(_StepBase):
    type: Literal["top_n"]
    column: str | None = None
    n: int = Field(default=10, ge=1, le=1000)
    direction: Literal["asc", "desc"] = "desc"


class LimitStep(_StepBase):
    type: Literal["limit"]
    n: int = Field(default=50, ge=1, le=1000)


class ExportStep(_StepBase):
    type: Literal["export"]
    columns: list[str] = Field(min_length=1, max_length=30)
    filters: list[FilterCondition] = Field(default_factory=list, max_length=10)
    limit: int | None = Field(default=None, ge=1, le=100_000)


PlanStep = Annotated[
    FilterStep
    | GroupAggStep
    | ComparePeriodStep
    | AnomalyDetectStep
    | AttributeStep
    | DrilldownStep
    | SortStep
    | TopNStep
    | LimitStep
    | ExportStep,
    Field(discriminator="type"),
]

STEP_MODEL_BY_TYPE: dict[str, type[_StepBase]] = {
    "filter": FilterStep,
    "group_agg": GroupAggStep,
    "compare_period": ComparePeriodStep,
    "anomaly_detect": AnomalyDetectStep,
    "attribute": AttributeStep,
    "drilldown": DrilldownStep,
    "sort": SortStep,
    "top_n": TopNStep,
    "limit": LimitStep,
    "export": ExportStep,
}


class AnalysisPlan(BaseModel):
    """一次问数的完整计划（单表；多表 join 不在 MVP 范围）。"""

    model_config = ConfigDict(extra="ignore")

    table: str | None = Field(default=None, max_length=255)
    intent: PlanIntent = "query"
    rationale: str | None = Field(default=None, max_length=1000)
    steps: list[PlanStep] = Field(min_length=1, max_length=20)


# ---------------------------------------------------------------------------
# 解析 / 序列化 / 哈希
# ---------------------------------------------------------------------------


def _pydantic_errors(exc: ValidationError) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for item in exc.errors()[:20]:
        location = ".".join(str(part) for part in item.get("loc", ()))
        errors.append(
            {
                "code": "INVALID_PLAN_STRUCTURE",
                "field": location,
                "message": str(item.get("msg", "计划结构不合法")),
                "step_id": None,
            }
        )
    return errors


def parse_plan(data: Any) -> AnalysisPlan:
    """把 LLM/接口输入解析为强类型计划；结构错误可直接反馈给 LLM 修正。"""
    if isinstance(data, AnalysisPlan):
        return data
    if not isinstance(data, dict):
        raise PlanValidationError("分析计划必须是 JSON 对象", details={"errors": []})
    try:
        return AnalysisPlan.model_validate(data)
    except ValidationError as exc:
        raise PlanValidationError(
            "分析计划结构不合法",
            details={"errors": _pydantic_errors(exc)},
        ) from exc


def plan_to_dict(plan: AnalysisPlan) -> dict[str, Any]:
    return plan.model_dump(mode="json", exclude_none=False)


def plan_hash(plan: AnalysisPlan | dict[str, Any]) -> str:
    """规范化 JSON 的 SHA-256；用于结果缓存键 ``(dataset_id, version, plan_hash)``。"""
    payload = plan_to_dict(plan) if isinstance(plan, AnalysisPlan) else plan
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 中文步骤摘要（预览 / 轨迹用，人读得懂的第一层）
# ---------------------------------------------------------------------------


def _metric_label(metric: MetricSpec) -> str:
    function_names = {
        "sum": "求和",
        "avg": "均值",
        "count": "计数",
        "max": "最大值",
        "min": "最小值",
        "distinct": "去重计数",
    }
    column = metric.column or "*"
    return f"{function_names[metric.function]}({column})"


def step_summary(step: _StepBase) -> str:
    """生成确定性中文摘要；LLM 给出的 summary 仅在合法时使用。"""
    if step.summary and step.summary.strip():
        return step.summary.strip()
    if isinstance(step, FilterStep):
        cond = step.condition
        if cond.op == "between" and isinstance(cond.value, (list, tuple)) and len(cond.value) == 2:
            text = f"{cond.value[0]} ~ {cond.value[1]}"
        elif cond.op == "in" and isinstance(cond.value, (list, tuple)):
            text = "、".join(str(item) for item in cond.value[:6])
        else:
            text = str(cond.value)
        op_names = {"eq": "=", "in": "属于", "gt": ">", "lt": "<", "between": "介于"}
        return f"筛选「{cond.column}」{op_names[cond.op]} {text}"
    if isinstance(step, GroupAggStep):
        dims = "、".join(step.dimensions) if step.dimensions else "全表"
        metrics = "、".join(_metric_label(metric) for metric in step.metrics)
        return f"按「{dims}」分组汇总 {metrics}"
    if isinstance(step, ComparePeriodStep):
        return f"对比「{step.metric}」最近两个{_granularity_label(step.granularity)}期"
    if isinstance(step, AnomalyDetectStep):
        method_label = {"ratio": "环比阈值", "zscore": "z-score 阈值", "mad": "稳健 MAD 阈值"}[
            step.method
        ]
        threshold_label = "默认" if step.threshold is None else str(step.threshold)
        return (
            f"检测「{step.metric}」按{_granularity_label(step.granularity)}的异动"
            f"（{method_label} {threshold_label}）"
        )
    if isinstance(step, AttributeStep):
        return (
            f"按「{'、'.join(step.dimensions)}」拆解「{step.metric}」"
            f"最近两个{_granularity_label(step.granularity)}期的变化贡献"
        )
    if isinstance(step, DrilldownStep):
        metric = f"「{step.metric}」" if step.metric else "行数"
        return f"下钻：按「{'、'.join(step.dimensions)}」分解 {metric}"
    if isinstance(step, SortStep):
        return (
            f"按「{step.column or '最后一列'}」{'升序' if step.direction == 'asc' else '降序'}排序"
        )
    if isinstance(step, TopNStep):
        label = "最小" if step.direction == "asc" else "最大"
        column = step.column or "最后一列"
        return f"取「{column}」{label}的 {step.n} 行"
    if isinstance(step, LimitStep):
        return f"最多返回 {step.n} 行"
    if isinstance(step, ExportStep):
        return f"导出明细列：{'、'.join(step.columns)}"
    return step.type


def _granularity_label(granularity: str) -> str:
    return {"day": "日", "week": "周", "month": "月", "quarter": "季", "year": "年"}.get(
        granularity, granularity
    )


def plan_summary(plan: AnalysisPlan) -> str:
    return " → ".join(step_summary(step) for step in plan.steps)


def plan_preview(plan: AnalysisPlan, sqls: list[str] | None = None) -> dict[str, Any]:
    """给前端预览面板的计划视图（步骤 + 可选 SQL）。"""
    steps: list[dict[str, Any]] = []
    for index, step in enumerate(plan.steps):
        item: dict[str, Any] = {
            "id": step.id,
            "type": step.type,
            "summary": step_summary(step),
        }
        if sqls is not None and index < len(sqls):
            item["sql"] = sqls[index]
        steps.append(item)
    return {
        "table": plan.table,
        "intent": plan.intent,
        "rationale": plan.rationale,
        "steps": steps,
    }


def step_ids(plan: AnalysisPlan) -> list[str]:
    return [step.id for step in plan.steps]


__all__ = [
    "STEP_MODEL_BY_TYPE",
    "AnalysisPlan",
    "AnomalyDetectStep",
    "AttributeStep",
    "ComparePeriodStep",
    "DrilldownStep",
    "ExportStep",
    "FilterCondition",
    "FilterStep",
    "GroupAggStep",
    "LimitStep",
    "MetricSpec",
    "SortStep",
    "StepType",
    "TopNStep",
    "parse_plan",
    "plan_hash",
    "plan_preview",
    "plan_summary",
    "plan_to_dict",
    "step_ids",
    "step_summary",
]

# PlanGenerationError 在此导出便于上层捕获（避免多入口导入）
__all__.append("PlanGenerationError")
