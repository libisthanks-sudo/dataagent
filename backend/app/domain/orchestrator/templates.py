"""引导式模板计划器（无 LLM 的确定性降级路径）。

架构文档 2.9：LLM 不可用时，预置问题模板直接映射为分析计划走确定性执行。
P1 的模板覆盖问数（S1）与基础对比/异动计划；它同时也是单测与演示环境
在没有外部 LLM 凭据时的默认计划器。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.config import Settings
from app.domain.execution.plan import (
    AnalysisPlan,
    AnomalyDetectStep,
    AttributeStep,
    ComparePeriodStep,
    FilterCondition,
    FilterStep,
    GroupAggStep,
    MetricSpec,
    SortStep,
    TopNStep,
)
from app.domain.execution.profile import ColumnInfo, DatasetProfile, TableInfo
from app.errors import PlanGenerationError

_INSIGHT_HINTS = ("为什么", "原因", "异动", "降了", "跌了", "上涨", "下降", "涨了", "变化", "归因")
_COMPARE_HINTS = ("环比", "同比", "对比", "较上期")
_COUNT_HINTS = ("多少行", "多少条", "数量", "几条", "计数")
_LAST_MONTH_HINTS = ("上月", "上个月", "最近一个月", "最近1个月", "最近一期", "上一个周期")
_THIS_MONTH_HINTS = ("本月", "这个月", "当期")
_CARRY_HINTS = ("其中", "里面", "继续", "再按", "下钻", "细分")
_TOP_PATTERN = re.compile(r"(?:top|前)\s*(\d{1,3})", re.IGNORECASE)


@dataclass(slots=True)
class TemplatePlanResult:
    plan: AnalysisPlan
    notes: list[str] = field(default_factory=list)
    degraded_reason: str | None = None


class TemplatePlanner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def build(
        self,
        question: str,
        dataset: DatasetProfile,
        filters: list[dict[str, object]] | None = None,
    ) -> TemplatePlanResult:
        text = str(question or "").strip()
        if not text:
            raise PlanGenerationError("问题不能为空")
        table = self._pick_table(text, dataset)
        notes: list[str] = []

        metric = self._pick_metric(text, table)
        time_column = self._pick_time_column(table)
        dimensions = self._pick_dimensions(text, table, time_column)

        steps: list[object] = []
        step_index = 1

        def next_id() -> str:
            nonlocal step_index
            step_id = f"step_{step_index}"
            step_index += 1
            return step_id

        # 多轮下钻：继承会话 filter 栈
        inherited = self._inherited_filters(filters or [], table, text)
        for condition in inherited:
            steps.append(FilterStep(id=next_id(), type="filter", condition=condition))

        intent = "query"

        if any(hint in text for hint in _INSIGHT_HINTS) and metric is not None:
            if time_column is None:
                raise PlanGenerationError(
                    "该问题需要时间列做异动/归因分析，但数据集中没有识别到时间列"
                )
            period_count = int(time_column.temporal.get("period_count") or 0)
            if period_count < 2:
                raise PlanGenerationError(
                    "该文件缺少至少 2 个历史周期，无法做时间异动；请改为问数或上传含历史周期的数据"
                )
            intent = "attribution"
            granularity = str(time_column.temporal.get("granularity") or "month")
            attribute_dims = dimensions or self._default_dimensions(table, time_column)
            steps.extend(
                [
                    AnomalyDetectStep(
                        id=next_id(),
                        type="anomaly_detect",
                        metric=metric.name,
                        time_column=time_column.name,
                        granularity=granularity,
                        threshold=0.05,
                        method="ratio",
                        aggregation="sum",
                    ),
                    AttributeStep(
                        id=next_id(),
                        type="attribute",
                        metric=metric.name,
                        time_column=time_column.name,
                        granularity=granularity,
                        dimensions=[dimension.name for dimension in attribute_dims[:3]],
                        top_k=5,
                        aggregation="sum",
                    ),
                ]
            )
            return TemplatePlanResult(
                plan=AnalysisPlan(
                    table=table.name, intent=intent, steps=steps, rationale="规则模板：异动归因"
                ),
                notes=notes,
            )

        if any(hint in text for hint in _COMPARE_HINTS) and metric is not None:
            if time_column is None:
                raise PlanGenerationError("周期对比需要时间列，但数据集中没有识别到时间列")
            intent = "compare"
            steps.append(
                ComparePeriodStep(
                    id=next_id(),
                    type="compare_period",
                    metric=metric.name,
                    time_column=time_column.name,
                    granularity=str(time_column.temporal.get("granularity") or "month"),
                    aggregation="sum",
                )
            )
            return TemplatePlanResult(
                plan=AnalysisPlan(
                    table=table.name, intent=intent, steps=steps, rationale="规则模板：周期对比"
                ),
                notes=notes,
            )

        # 问数 S1：相对时间筛选 → 分组聚合 → 排序
        if time_column is not None and metric is not None:
            period_value = self._relative_period(text, time_column)
            if period_value is not None:
                steps.append(
                    FilterStep(
                        id=next_id(),
                        type="filter",
                        condition=FilterCondition(
                            column=time_column.name, op="eq", value=period_value
                        ),
                    )
                )

        if metric is None:
            if any(hint in text for hint in _COUNT_HINTS) or not self._metric_columns(table):
                metric_spec = MetricSpec(column=None, function="count")
            else:
                raise PlanGenerationError(
                    "无法从问题中识别要分析的指标；请明确指标名（可用指标："
                    + "、".join(column.name for column in self._metric_columns(table))
                    + "）"
                )
        else:
            metric_spec = MetricSpec(column=metric.name, function="sum")

        dimensions = dimensions[:4]
        if dimensions:
            metric_alias = _metric_alias(metric_spec)
            steps.append(
                GroupAggStep(
                    id=next_id(),
                    type="group_agg",
                    dimensions=[dimension.name for dimension in dimensions],
                    metrics=[metric_spec],
                )
            )
            top_n = _top_n(text)
            if top_n is not None:
                steps.append(
                    TopNStep(
                        id=next_id(), type="top_n", column=metric_alias, n=top_n, direction="desc"
                    )
                )
            else:
                steps.append(
                    SortStep(id=next_id(), type="sort", column=metric_alias, direction="desc")
                )
            intent = "drilldown" if inherited else "query"
        else:
            steps.append(
                GroupAggStep(
                    id=next_id(),
                    type="group_agg",
                    dimensions=[],
                    metrics=[metric_spec],
                )
            )

        if not steps:  # pragma: no cover - 防御性兜底
            raise PlanGenerationError("无法为该问题生成分析计划，请补充指标与维度")

        return TemplatePlanResult(
            plan=AnalysisPlan(
                table=table.name, intent=intent, steps=steps, rationale="规则模板：问数"
            ),
            notes=notes,
        )

    # ------------------------------------------------------------------
    # 列选择
    # ------------------------------------------------------------------
    @staticmethod
    def _pick_table(text: str, dataset: DatasetProfile) -> TableInfo:
        if len(dataset.tables) == 1:
            return dataset.tables[0]
        lowered = text.lower()
        matches = [table for table in dataset.tables if table.name.lower() in lowered]
        if len(matches) == 1:
            return matches[0]
        return dataset.tables[0]

    @staticmethod
    def _metric_columns(table: TableInfo) -> list[ColumnInfo]:
        return [column for column in table.columns if column.semantic_type == "metric"]

    def _pick_metric(self, text: str, table: TableInfo) -> ColumnInfo | None:
        candidates = self._metric_columns(table)
        if not candidates:
            return None
        scored: list[tuple[int, ColumnInfo]] = []
        for column in candidates:
            score = _mention_score(text, column)
            if score:
                scored.append((score, column))
        if scored:
            scored.sort(key=lambda item: (-item[0], item[1].metric_kind != "summable"))
            return scored[0][1]
        # 没点名指标：优先唯一可加指标，其次第一个指标列
        summable = [column for column in candidates if column.metric_kind == "summable"]
        if len(summable) == 1:
            return summable[0]
        if len(candidates) == 1:
            return candidates[0]
        # 有多个指标且未点名：如果问题是计数类，交给 count
        return candidates[0] if not any(hint in text for hint in _COUNT_HINTS) else None

    @staticmethod
    def _pick_time_column(table: TableInfo) -> ColumnInfo | None:
        candidates = [column for column in table.columns if column.is_temporal]
        if not candidates:
            return None
        candidates.sort(
            key=lambda column: int(column.temporal.get("period_count") or 0), reverse=True
        )
        return candidates[0]

    def _pick_dimensions(
        self, text: str, table: TableInfo, time_column: ColumnInfo | None
    ) -> list[ColumnInfo]:
        dimensions: list[ColumnInfo] = []
        for column in table.columns:
            if column is time_column:
                continue
            if not column.is_dimension:
                continue
            if column.semantic_type in {"id", "text"} and not _mentioned(text, column):
                continue
            if _mentioned(text, column):
                dimensions.append(column)
        if not dimensions and any(
            hint in text for hint in ("各", "占比", "比例", "分布", "排名", "top", "前")
        ):
            categorical = [
                column
                for column in table.columns
                if column.semantic_type == "categorical" and column is not time_column
            ]
            if categorical:
                dimensions.append(categorical[0])
        if time_column is not None and any(
            hint in text for hint in ("各月", "按月", "每月", "逐月", "各期")
        ):
            dimensions.append(time_column)
        return dimensions

    @staticmethod
    def _default_dimensions(table: TableInfo, time_column: ColumnInfo | None) -> list[ColumnInfo]:
        return [
            column
            for column in table.columns
            if column.semantic_type == "categorical" and column is not time_column
        ]

    # ------------------------------------------------------------------
    # 时间 / 上下文
    # ------------------------------------------------------------------
    @staticmethod
    def _relative_period(text: str, time_column: ColumnInfo) -> str | None:
        if not any(hint in text for hint in (*_LAST_MONTH_HINTS, *_THIS_MONTH_HINTS)):
            return None
        latest = time_column.temporal.get("max")
        return str(latest) if latest not in (None, "") else None

    def _inherited_filters(
        self,
        filters: list[dict[str, object]],
        table: TableInfo,
        text: str,
    ) -> list[FilterCondition]:
        if not any(hint in text for hint in _CARRY_HINTS):
            return []
        inherited: list[FilterCondition] = []
        for item in filters:
            column_name = str(item.get("column") or "")
            column, _ = table.resolve_column(column_name)
            if column is None:
                continue
            try:
                inherited.append(
                    FilterCondition(
                        column=column.name,
                        op=str(item.get("op") or "eq"),  # type: ignore[arg-type]
                        value=item.get("value"),
                    )
                )
            except Exception:  # pragma: no cover - 旧上下文的坏数据不影响新计划
                continue
        return inherited


def _metric_alias(metric: MetricSpec) -> str:
    if metric.function == "count" and not metric.column:
        return "行数"
    return f"{metric.column}_{metric.function}"


def _mentioned(text: str, column: ColumnInfo) -> bool:
    return _mention_score(text, column) > 0


def _mention_score(text: str, column: ColumnInfo) -> int:
    lowered = text.lower()
    score = 0
    name = column.name.lower()
    if name and name in lowered:
        score = max(score, 3)
    for synonym in column.synonyms:
        token = synonym.lower()
        if token and token in lowered:
            score = max(score, 2)
    return score


def _top_n(text: str) -> int | None:
    match = _TOP_PATTERN.search(text)
    if match:
        value = int(match.group(1))
        if 1 <= value <= 1000:
            return value
    if "最多" in text or "前几" in text:
        return 10
    return None


__all__ = ["TemplatePlanResult", "TemplatePlanner"]
