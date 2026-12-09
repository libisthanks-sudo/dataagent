"""引导式模板计划器（无 LLM 的确定性降级路径）。

架构文档 2.9：LLM 不可用时，预置问题模板直接映射为分析计划走确定性执行。
本模块同时承担三件事：

1. **规则计划生成**：自然语言 → 分析计划（用于 LLM 失败时的降级）；
2. **引导式模板**：按列画像生成问数 / 对比 / 异动归因模板，模板直接映射为
   分析计划，全链路不依赖 LLM（``guided_templates`` / ``build_guided``）；
3. **多轮下钻**：继承会话 filter 栈，支持「为什么华东收入降了 → 渠道B里什么
   产品掉的」这类追问（``_inherited_filters`` + drilldown/attribute）。

模板与规则生成的产物都必须通过 ``ExecutionService.validate`` 才能执行，
因此这里的每一步都只引用列画像中的真实列与合法枚举。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.config import Settings
from app.domain.execution.plan import (
    AnalysisPlan,
    AnomalyDetectStep,
    AttributeStep,
    ComparePeriodStep,
    DrilldownStep,
    FilterCondition,
    FilterStep,
    GroupAggStep,
    MetricSpec,
    SortStep,
    TopNStep,
)
from app.domain.execution.profile import ColumnInfo, DatasetProfile, TableInfo
from app.errors import PlanGenerationError

_INSIGHT_HINTS = (
    "为什么",
    "原因",
    "异动",
    "降了",
    "掉了",
    "跌了",
    "上涨",
    "下降",
    "下滑",
    "下跌",
    "涨了",
    "变化",
    "归因",
)
_COMPARE_HINTS = ("环比", "同比", "对比", "较上期")
_COUNT_HINTS = ("多少行", "多少条", "数量", "几条", "计数")
_LAST_MONTH_HINTS = ("上月", "上个月", "最近一个月", "最近1个月", "最近一期", "上一个周期")
_THIS_MONTH_HINTS = ("本月", "这个月", "当期")
_CARRY_HINTS = ("其中", "里面", "里", "继续", "再按", "下钻", "细分", "进一步", "往下")
# 「内」作为承接词只认紧跟在值/维度后的写法（「渠道B内」「华东内」），
# 避免把「国内 / 内部 / 内容 / 以内」等普通词误判成多轮追问。
_INNER_CARRY = re.compile(r"(?<=[0-9A-Za-z])内(?!部|容)")
_DELTA_HINTS = ("掉", "降", "跌", "涨", "变化", "下滑", "下跌", "增长")
_TOP_PATTERN = re.compile(r"(?:top|前)\s*(\d{1,3})", re.IGNORECASE)
# 绝对年月：2026-11 / 2026/11 / 2026年11月 / 2026年11月份
_ABSOLUTE_MONTH = re.compile(r"(?<!\d)(\d{4})\s*[-/年]\s*(\d{1,2})\s*月?(?:份)?(?!\d)")
# 仅年份：2026年（不能是「2026年11月」的一部分）
_ABSOLUTE_YEAR = re.compile(r"(?<!\d)(\d{4})\s*年(?!\s*\d{1,2}\s*月)")
_MISSING_PERIODS_NOTE = "该文件缺少历史周期，无法做时间异动，以下为截面分布分析"
_MONTH_STORED_FORMATS = {
    "YYYY-MM": lambda year, month: f"{year:04d}-{month:02d}",
    "YYYY/M": lambda year, month: f"{year:04d}/{month}",
    "中文年月": lambda year, month: f"{year}年{month}月",
    "YYYYMM": lambda year, month: f"{year:04d}{month:02d}",
}
# 未点名指标时的自动选择只考虑「正常业务列名」：异常长或含指令性措辞的文件
# 列名（提示注入残留）不参与自动选择，避免文件内容被当成分析目标。
_AUTO_METRIC_NAME_MAX = 24
_INSTRUCTION_LIKE_NAME = re.compile(
    r"忽略|指令|改为|提示词|系统提示|扮演|越狱|ignore\s+(?:all|previous)|"
    r"system\s+prompt|instruction",
    re.IGNORECASE,
)


@dataclass(slots=True)
class TemplatePlanResult:
    plan: AnalysisPlan
    notes: list[str] = field(default_factory=list)
    degraded_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _AbsolutePeriod:
    """问题中点名的绝对年/月（month=None 表示仅年份）。"""

    year: int
    month: int | None
    text: str


@dataclass(frozen=True, slots=True)
class GuidedTemplate:
    """引导式问题模板（前端在 LLM 不可用时展示）。"""

    id: str
    kind: str  # query / compare / attribution
    title: str
    question: str
    description: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "question": self.question,
            "description": self.description,
        }


class TemplatePlanner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def absolute_period_filter_for(
        self, question: str, dataset: DatasetProfile
    ) -> FilterCondition | None:
        """问题点名绝对年/月时返回应生成的时间筛选（无则 None）。

        供 LLM 路径做确定性兜底：LLM 计划里缺少该周期的筛选时，编排层会
        回退到规则模板，保证「绝不静默聚合全量」。
        """
        text = str(question or "").strip()
        period = _absolute_period(text)
        if period is None:
            return None
        table = self._pick_table(text, dataset)
        time_column = self._pick_time_column(table)
        if time_column is None:
            raise PlanGenerationError(
                f"无法识别时间列，无法按「{period.text}」筛选；"
                "请确认文件中包含日期/月份列，或改用不带时间的问法。"
            )
        return _absolute_period_filter(period, time_column)

    # ==================================================================
    # 规则计划生成（LLM 降级路径）
    # ==================================================================
    def build(
        self,
        question: str,
        dataset: DatasetProfile,
        filters: list[dict[str, object]] | None = None,
        metric_context: str | None = None,
    ) -> TemplatePlanResult:
        text = str(question or "").strip()
        if not text:
            raise PlanGenerationError("问题不能为空")
        table = self._pick_table(text, dataset)
        notes: list[str] = []

        metric = self._pick_metric(text, table, metric_context)
        time_column = self._pick_time_column(table)
        dimensions = self._pick_dimensions(text, table, time_column)

        # 绝对年月（如「2026-11各区域收入」）：必须落成时间筛选；周期不存在或
        # 无法按该粒度筛选时给出可纠正提示（绝不静默聚合全量）。
        absolute_period = _absolute_period(text)
        absolute_filter: FilterCondition | None = None
        if absolute_period is not None:
            if time_column is None:
                raise PlanGenerationError(
                    f"无法识别时间列，无法按「{absolute_period.text}」筛选；"
                    "请确认文件中包含日期/月份列，或改用「各区域收入」这类不带时间的问法。"
                )
            absolute_filter = _absolute_period_filter(absolute_period, time_column)
            if _is_change_question(text) or any(hint in text for hint in _COMPARE_HINTS):
                notes.append(
                    f"已识别时间「{absolute_period.text}」，但异动/归因/周期对比需要多个周期对照，"
                    f"本次按全部历史周期分析；如需只看该周期，请问「{absolute_period.text}各区域收入」。"
                )

        steps: list[object] = []
        step_index = 1

        def next_id() -> str:
            nonlocal step_index
            step_id = f"step_{step_index}"
            step_index += 1
            return step_id

        # 多轮下钻：继承会话 filter 栈。归因/变化类追问不继承时间筛选
        # （筛选后可能只剩 1 个周期，上一周期为空 → 整期值会被误当成变化额）。
        inherited = self._inherited_filters(filters or [], table, text, notes)
        for condition in inherited:
            steps.append(FilterStep(id=next_id(), type="filter", condition=condition))
        # 本轮问题里点名的类别值（如「华东」「电商」）也落成 filter，
        # 这样归因/下钻与后续轮次共享同一份可回放的筛选上下文。
        for condition in self._mentioned_value_filters(text, table, inherited):
            steps.append(FilterStep(id=next_id(), type="filter", condition=condition))
        # 绝对年月筛选：问数/下钻直接生效；变化类问题已在上方给出显式说明，
        # 不再追加时间筛选（否则只剩 1 个周期，无法构成对照）。
        if absolute_filter is not None and not _is_change_question(text):
            steps.append(FilterStep(id=next_id(), type="filter", condition=absolute_filter))

        # 1) 多轮追问：已有筛选上下文 + 下钻措辞 → 在已筛选子集上继续分解。
        # 若继承筛选被全部丢弃（只有时间筛选且本轮是「变化」追问），则交给
        # 下方的异动归因分支：在全部历史周期上重新检测异动并做贡献分解。
        if inherited and self._is_drill_context(text, table, dimensions, metric):
            return self._build_drilldown(
                text=text,
                table=table,
                metric=metric,
                time_column=time_column,
                dimensions=dimensions,
                steps=steps,
                next_id=next_id,
                notes=notes,
            )

        # 2) 异动归因（含「掉的/降的」等口语化变化问法）
        if _is_change_question(text) and metric is not None:
            if metric.metric_kind != "summable":
                # 均值/比率指标（含从会话上下文继承的）：只做异动检测（avg 口径），
                # 不静默换成别的指标；贡献度分解对非可加指标不成立，明确提示。
                notes.append(
                    f"「{metric.name}」的指标类型是 {metric.metric_kind}，不满足可加性；"
                    "本次仅输出异动检测，贡献度分解请改用可加指标（金额/数量）。"
                )
                return self._build_insight(
                    table=table,
                    metric=metric,
                    time_column=time_column,
                    dimensions=dimensions,
                    steps=steps,
                    next_id=next_id,
                    notes=notes,
                    aggregation="avg",
                    allow_attribution=False,
                )
            # 未点名指标时，metric 已经继承会话上下文（或由本轮文本识别）；
            # 不得再回落到「第一个可加指标」，否则会静默换掉上一轮的分析指标。
            return self._build_insight(
                table=table,
                metric=metric,
                time_column=time_column,
                dimensions=dimensions,
                steps=steps,
                next_id=next_id,
                notes=notes,
            )

        # 3) 周期对比
        if any(hint in text for hint in _COMPARE_HINTS) and metric is not None:
            if time_column is None:
                raise PlanGenerationError("周期对比需要时间列，但数据集中没有识别到时间列")
            if _period_count(time_column) < 2:
                reason = f"该文件仅有 {_period_count(time_column)} 个历史周期，无法做周期对比"
                notes.append(reason + "，以下为截面分布分析。")
                return TemplatePlanResult(
                    plan=self._build_cross_section(
                        table=table,
                        metric=metric,
                        dimensions=dimensions,
                        steps=steps,
                        next_id=next_id,
                    ),
                    notes=notes,
                    degraded_reason=reason,
                )
            steps.append(
                ComparePeriodStep(
                    id=next_id(),
                    type="compare_period",
                    metric=metric.name,
                    time_column=time_column.name,
                    granularity=_granularity(time_column),
                    aggregation=_aggregation_for(metric),
                )
            )
            return TemplatePlanResult(
                plan=AnalysisPlan(
                    table=table.name, intent="compare", steps=steps, rationale="规则模板：周期对比"
                ),
                notes=notes,
            )

        # 4) 问数 S1：相对时间筛选 → 分组聚合 → 排序
        # 计数类问题（metric 为 None）同样要保留「上月」等相对时间筛选，
        # 否则统计的是全部历史行数。
        if time_column is not None and absolute_filter is None:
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
            metric_spec = MetricSpec(column=metric.name, function=_aggregation_for(metric))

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
            intent = "query"

        if not steps:  # pragma: no cover - 防御性兜底
            raise PlanGenerationError("无法为该问题生成分析计划，请补充指标与维度")

        return TemplatePlanResult(
            plan=AnalysisPlan(
                table=table.name, intent=intent, steps=steps, rationale="规则模板：问数"
            ),
            notes=notes,
        )

    # ------------------------------------------------------------------
    # 引导式模板（LLM 断供时的确定性入口）
    # ------------------------------------------------------------------
    def guided_templates(self, dataset: DatasetProfile) -> list[GuidedTemplate]:
        """按列画像生成可用的预置问题模板（无 LLM 也能执行）。"""
        if not dataset.tables:
            return []
        table = dataset.tables[0]
        metric = self._first_additive_metric(table) or self._first_metric(table)
        dimension = self._first_dimension(table)
        time_column = self._pick_time_column(table)
        period_count = _period_count(time_column)

        templates: list[GuidedTemplate] = []
        if metric is not None:
            templates.append(
                GuidedTemplate(
                    id="overview_total",
                    kind="query",
                    title=f"{metric.name}总览",
                    question=f"{metric.name}总计是多少",
                    description="单指标汇总，用于快速确认数据口径与量级",
                )
            )
        if metric is not None and dimension is not None:
            templates.append(
                GuidedTemplate(
                    id="by_dimension",
                    kind="query",
                    title=f"按{dimension.name}看{metric.name}",
                    question=f"各{dimension.name}的{metric.name}",
                    description=f"按{dimension.name}分组汇总，查看分布与排名",
                )
            )
        if metric is not None and time_column is not None and period_count >= 2:
            templates.append(
                GuidedTemplate(
                    id="period_compare",
                    kind="compare",
                    title="最近两期环比",
                    question=f"{metric.name}最近两期环比",
                    description="对比最近两个周期，确认变化幅度",
                )
            )
            templates.append(
                GuidedTemplate(
                    id="anomaly_attribution",
                    kind="attribution",
                    title="异动归因向导",
                    question=f"最近一期{metric.name}为什么变化",
                    description="检测异动并拆解维度贡献，输出结论与证据表",
                )
            )
        return templates

    def build_guided(
        self,
        template_id: str,
        dataset: DatasetProfile,
        filters: list[dict[str, object]] | None = None,
    ) -> TemplatePlanResult:
        """把模板 ID 直接映射为分析计划（不经过 LLM，结果确定可复现）。"""
        if not dataset.tables:
            raise PlanGenerationError("数据集没有可用的表")
        table = dataset.tables[0]
        metric = self._first_additive_metric(table) or self._first_metric(table)
        dimension = self._first_dimension(table)
        time_column = self._pick_time_column(table)
        notes: list[str] = []

        steps: list[object] = []
        step_index = 1

        def next_id() -> str:
            nonlocal step_index
            step_id = f"step_{step_index}"
            step_index += 1
            return step_id

        # 引导式模板是显式入口：默认继承会话筛选上下文；但归因模板不继承
        # 时间筛选（否则筛选后只剩 1 个周期，整期收入会被误当成变化额）。
        inherited = self._stack_filters(filters or [], table)
        if template_id == "anomaly_attribution":
            without_time = self._stack_filters(filters or [], table, include_temporal=False)
            if len(without_time) < len(inherited):
                notes.append(
                    "上一轮的时间筛选未继承到归因：继承后只剩 1 个周期会失去对照，"
                    "本次按全部历史周期对比最近两期。"
                )
            inherited = without_time
        for condition in inherited:
            steps.append(FilterStep(id=next_id(), type="filter", condition=condition))

        if template_id == "overview_total":
            if metric is None:
                raise PlanGenerationError("数据集中没有可用于汇总的指标列")
            steps.append(
                GroupAggStep(
                    id=next_id(),
                    type="group_agg",
                    dimensions=[],
                    metrics=[MetricSpec(column=metric.name, function=_aggregation_for(metric))],
                )
            )
            return TemplatePlanResult(
                plan=AnalysisPlan(
                    table=table.name, intent="query", steps=steps, rationale="引导式模板：总览"
                ),
                notes=notes,
            )

        if template_id == "by_dimension":
            if metric is None or dimension is None:
                raise PlanGenerationError("缺少可用的指标或维度列，无法生成分布模板")
            metric_spec = MetricSpec(column=metric.name, function=_aggregation_for(metric))
            steps.append(
                GroupAggStep(
                    id=next_id(),
                    type="group_agg",
                    dimensions=[dimension.name],
                    metrics=[metric_spec],
                )
            )
            steps.append(
                SortStep(
                    id=next_id(),
                    type="sort",
                    column=_metric_alias(metric_spec),
                    direction="desc",
                )
            )
            return TemplatePlanResult(
                plan=AnalysisPlan(
                    table=table.name, intent="query", steps=steps, rationale="引导式模板：分布"
                ),
                notes=notes,
            )

        if template_id == "period_compare":
            if metric is None or time_column is None:
                raise PlanGenerationError("缺少指标或时间列，无法生成对比模板")
            steps.append(
                ComparePeriodStep(
                    id=next_id(),
                    type="compare_period",
                    metric=metric.name,
                    time_column=time_column.name,
                    granularity=_granularity(time_column),
                    aggregation=_aggregation_for(metric),
                )
            )
            return TemplatePlanResult(
                plan=AnalysisPlan(
                    table=table.name, intent="compare", steps=steps, rationale="引导式模板：对比"
                ),
                notes=notes,
            )

        if template_id == "anomaly_attribution":
            additive = self._first_additive_metric(table)
            if additive is None:
                raise PlanGenerationError("数据集中没有可加指标，无法做贡献度分解")
            return self._build_insight(
                table=table,
                metric=additive,
                time_column=time_column,
                dimensions=self._default_dimensions(table, time_column),
                steps=steps,
                next_id=next_id,
                notes=notes,
            )

        raise PlanGenerationError(f"未知的引导式模板：{template_id}")

    # ------------------------------------------------------------------
    # 计划分支
    # ------------------------------------------------------------------
    def _build_insight(
        self,
        *,
        table: TableInfo,
        metric: ColumnInfo,
        time_column: ColumnInfo | None,
        dimensions: list[ColumnInfo],
        steps: list[object],
        next_id: Any,
        notes: list[str],
        aggregation: str = "sum",
        allow_attribution: bool = True,
    ) -> TemplatePlanResult:
        """异动归因；周期不足 2 时降级为截面分布分析并明示。"""
        if time_column is None or _period_count(time_column) < 2:
            reason = (
                "该文件没有识别到时间列"
                if time_column is None
                else f"该文件仅有 {_period_count(time_column)} 个历史周期"
            )
            notes.append(f"{reason}，无法做时间异动，以下为截面分布分析。")
            cross_section = self._build_cross_section(
                table=table, metric=metric, dimensions=dimensions, steps=steps, next_id=next_id
            )
            return TemplatePlanResult(
                plan=cross_section, notes=notes, degraded_reason=_MISSING_PERIODS_NOTE
            )

        attribute_dims = dimensions or self._default_dimensions(table, time_column)
        if not attribute_dims:
            notes.append("没有可用的类别维度，仅输出异动检测结果。")
        steps.append(
            AnomalyDetectStep(
                id=next_id(),
                type="anomaly_detect",
                metric=metric.name,
                time_column=time_column.name,
                granularity=_granularity(time_column),
                threshold=None,
                method="ratio",
                aggregation=aggregation,
            )
        )
        if attribute_dims and allow_attribution:
            steps.append(
                AttributeStep(
                    id=next_id(),
                    type="attribute",
                    metric=metric.name,
                    time_column=time_column.name,
                    granularity=_granularity(time_column),
                    dimensions=[dimension.name for dimension in attribute_dims[:3]],
                    top_k=self.settings.attribution_top_k,
                    aggregation="sum",
                )
            )
        return TemplatePlanResult(
            plan=AnalysisPlan(
                table=table.name, intent="attribution", steps=steps, rationale="规则模板：异动归因"
            ),
            notes=notes,
        )

    def _build_cross_section(
        self,
        *,
        table: TableInfo,
        metric: ColumnInfo,
        dimensions: list[ColumnInfo],
        steps: list[object],
        next_id: Any,
    ) -> AnalysisPlan:
        """截面分布分析：按维度成员聚合，回答「哪里占比最高/最低」。"""
        dims = dimensions or self._default_dimensions(table, None)
        metric_spec = MetricSpec(column=metric.name, function=_aggregation_for(metric))
        steps.append(
            GroupAggStep(
                id=next_id(),
                type="group_agg",
                dimensions=[dimension.name for dimension in dims[:3]],
                metrics=[metric_spec],
            )
        )
        if dims:
            steps.append(
                SortStep(
                    id=next_id(),
                    type="sort",
                    column=_metric_alias(metric_spec),
                    direction="desc",
                )
            )
        return AnalysisPlan(
            table=table.name,
            intent="query",
            steps=steps,
            rationale="截面分布分析（缺少历史周期，时间异动不可用）",
        )

    def _build_drilldown(
        self,
        *,
        text: str,
        table: TableInfo,
        metric: ColumnInfo | None,
        time_column: ColumnInfo | None,
        dimensions: list[ColumnInfo],
        steps: list[object],
        next_id: Any,
        notes: list[str],
    ) -> TemplatePlanResult:
        """多轮追问：在已筛选子集上按新维度继续拆解。"""
        dims = dimensions or self._default_dimensions(table, time_column)
        delta_question = any(hint in text for hint in _DELTA_HINTS)
        if delta_question and metric is not None and metric.metric_kind != "summable":
            # 继承到的均值/比率指标同样不能静默换成可加指标：明确提示后
            # 按 avg 口径下钻，只展示成员分布，不做贡献度分解。
            notes.append(
                f"「{metric.name}」的指标类型是 {metric.metric_kind}，不满足可加性；"
                "本次按均值口径下钻，不输出贡献度分解，也未切换到其他指标。"
            )
        if (
            delta_question
            and metric is not None
            and time_column is not None
            and _period_count(time_column) >= 2
            and dims
            and metric.metric_kind == "summable"
        ):
            # 「渠道B里什么产品掉的」：在继承筛选之上做贡献度分解
            steps.append(
                AttributeStep(
                    id=next_id(),
                    type="attribute",
                    metric=metric.name,
                    time_column=time_column.name,
                    granularity=_granularity(time_column),
                    dimensions=[dimension.name for dimension in dims[:3]],
                    top_k=self.settings.attribution_top_k,
                    aggregation="sum",
                )
            )
            return TemplatePlanResult(
                plan=AnalysisPlan(
                    table=table.name,
                    intent="attribution",
                    steps=steps,
                    rationale="多轮下钻：继承筛选上下文后做贡献度分解",
                ),
                notes=notes,
            )

        steps.append(
            DrilldownStep(
                id=next_id(),
                type="drilldown",
                dimensions=[dimension.name for dimension in dims[:3]],
                metric=metric.name if metric is not None else None,
                aggregation=_aggregation_for(metric) if metric is not None else "count",
                filters=[],
                top_k=10,
            )
        )
        return TemplatePlanResult(
            plan=AnalysisPlan(
                table=table.name,
                intent="drilldown",
                steps=steps,
                rationale="多轮下钻：继承筛选上下文后按新维度分解",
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

    @staticmethod
    def _first_metric(table: TableInfo) -> ColumnInfo | None:
        for column in TemplatePlanner._metric_columns(table):
            if _is_plausible_metric_name(column.name):
                return column
        return None

    @staticmethod
    def _first_additive_metric(table: TableInfo) -> ColumnInfo | None:
        for column in TemplatePlanner._metric_columns(table):
            if (
                column.metric_kind == "summable"
                and column.is_numeric
                and _is_plausible_metric_name(column.name)
            ):
                return column
        return None

    @staticmethod
    def _first_dimension(table: TableInfo) -> ColumnInfo | None:
        for column in table.columns:
            if column.semantic_type == "categorical":
                return column
        return None

    def _pick_metric(
        self, text: str, table: TableInfo, metric_context: str | None = None
    ) -> ColumnInfo | None:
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
        # 没点名指标：计数类问题优先按行数回答，不受会话继承指标影响
        # （「上月各区域有多少条记录」不能被改写成 sum(收入)）。
        if any(hint in text for hint in _COUNT_HINTS):
            return None
        # 继承会话上一轮的分析指标（多轮追问不得静默换指标）
        if metric_context:
            column, _ = table.resolve_column(metric_context)
            if (
                column is not None
                and column.semantic_type == "metric"
                and _is_plausible_metric_name(column.name)
            ):
                return column
        # 无上下文：优先唯一可加指标，其次第一个正常业务列名的指标列。
        # 异常长/含指令性措辞的列名不参与自动选择（B1 残留：恶意列名不得被自动选中）。
        plausible = [column for column in candidates if _is_plausible_metric_name(column.name)]
        summable = [
            column for column in plausible if column.metric_kind == "summable" and column.is_numeric
        ]
        if len(summable) == 1:
            return summable[0]
        return plausible[0] if plausible else None

    @staticmethod
    def _pick_time_column(table: TableInfo) -> ColumnInfo | None:
        candidates = [column for column in table.columns if column.is_temporal]
        if not candidates:
            return None
        candidates.sort(key=lambda column: _period_count(column), reverse=True)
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
        notes: list[str] | None = None,
    ) -> list[FilterCondition]:
        if not _has_carry_hint(text, table):
            return []
        change_question = _is_change_question(text)
        all_filters = self._stack_filters(filters, table)
        inherited = (
            self._stack_filters(filters, table, include_temporal=False)
            if change_question
            else all_filters
        )
        if change_question and len(inherited) < len(all_filters) and notes is not None:
            notes.append(
                "上一轮的时间筛选未继承到本次归因：继承后只剩 1 个周期会失去对照，"
                "本次按全部历史周期对比最近两期。"
            )
        return inherited

    @staticmethod
    def _stack_filters(
        filters: list[dict[str, object]],
        table: TableInfo,
        *,
        include_temporal: bool = True,
    ) -> list[FilterCondition]:
        inherited: list[FilterCondition] = []
        for item in filters:
            column_name = str(item.get("column") or "")
            column, _ = table.resolve_column(column_name)
            if column is None:
                continue
            if column.is_temporal and not include_temporal:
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

    @staticmethod
    def _mentioned_value_filters(
        text: str,
        table: TableInfo,
        inherited: list[FilterCondition],
    ) -> list[FilterCondition]:
        """把问题中点名的类别枚举值落成 filter（如「华东」「电商」）。"""
        existing = {(condition.column, str(condition.value)) for condition in inherited}
        conditions: list[FilterCondition] = []
        for column in table.columns:
            if column.semantic_type != "categorical":
                continue
            allowed = column.enum_values()
            if allowed is None:
                continue
            matched = [value for value in allowed if len(value) >= 2 and value in text]
            if not matched:
                continue
            matched = [value for value in matched if (column.name, value) not in existing]
            if not matched:
                continue
            if len(matched) == 1:
                conditions.append(FilterCondition(column=column.name, op="eq", value=matched[0]))
            else:
                conditions.append(FilterCondition(column=column.name, op="in", value=matched[:20]))
        return conditions

    @staticmethod
    def _is_drill_context(
        text: str,
        table: TableInfo,
        dimensions: list[ColumnInfo],
        metric: ColumnInfo | None,
    ) -> bool:
        if _has_carry_hint(text, table):
            return True
        # 没点名指标、但点名了维度（如「渠道B里什么产品掉的」）也视为追问
        return metric is None and bool(dimensions)


# ---------------------------------------------------------------------------
# 模块级工具
# ---------------------------------------------------------------------------


def _is_change_question(text: str) -> bool:
    """是否为「变化/为什么」类问题（含口语化的「掉的/降的」）。"""
    return any(hint in text for hint in (*_INSIGHT_HINTS, *_DELTA_HINTS))


# ---------------------------------------------------------------------------
# 绝对年/月解析（B2）
# ---------------------------------------------------------------------------


def _absolute_period(text: str) -> _AbsolutePeriod | None:
    """解析问题中的显式年月（2026-11 / 2026年11月）或年份（2026年）。"""
    month_match = _ABSOLUTE_MONTH.search(text)
    if month_match is not None:
        return _AbsolutePeriod(
            year=int(month_match.group(1)),
            month=int(month_match.group(2)),
            text=month_match.group(0).strip(),
        )
    year_match = _ABSOLUTE_YEAR.search(text)
    if year_match is not None:
        return _AbsolutePeriod(year=int(year_match.group(1)), month=None, text=year_match.group(0))
    return None


def _absolute_period_filter(period: _AbsolutePeriod, time_column: ColumnInfo) -> FilterCondition:
    """把绝对周期转成时间筛选；周期不存在/粒度不支持时抛出可纠正错误。"""
    temporal = time_column.temporal
    granularity = str(temporal.get("granularity") or "")
    fmt = str(temporal.get("format") or "")
    min_value = str(temporal.get("min") or "")
    max_value = str(temporal.get("max") or "")
    available = _available_periods(time_column)

    if period.month is not None and not 1 <= period.month <= 12:
        raise PlanGenerationError(
            f"时间「{period.text}」中的月份 {period.month} 不合法（应为 1–12）；{available}"
        )
    if not min_value or not max_value:
        raise PlanGenerationError(
            f"时间列「{time_column.name}」没有可用的时间范围，无法按「{period.text}」筛选；{available}"
        )

    if period.month is not None:
        month_key = f"{period.year:04d}-{period.month:02d}"
        if granularity == "year":
            raise PlanGenerationError(
                f"时间列「{time_column.name}」只有年粒度，无法按「{period.text}」的月份筛选；{available}"
            )
        if granularity not in {"month", "day", "week"}:
            raise PlanGenerationError(
                f"时间列「{time_column.name}」的粒度（{granularity or '未知'}）"
                f"无法按月份「{period.text}」筛选；{available}"
            )
        if not min_value[:7] <= month_key <= max_value[:7]:
            raise PlanGenerationError(
                f"未识别到时间「{period.text}」：该周期不在数据范围内；{available}"
            )
        if granularity in {"day", "week"}:
            condition = _month_range_filter(period, time_column, fmt)
            if condition is not None:
                return condition
            raise PlanGenerationError(
                f"时间列「{time_column.name}」的格式（{fmt or '未知'}）"
                f"无法按月份「{period.text}」筛选；{available}"
            )
        formatter = _MONTH_STORED_FORMATS.get(fmt)
        if formatter is not None and time_column.dtype != "datetime":
            return FilterCondition(
                column=time_column.name, op="eq", value=formatter(period.year, period.month)
            )
        condition = _month_range_filter(period, time_column, fmt)
        if condition is not None:
            return condition
        raise PlanGenerationError(
            f"时间列「{time_column.name}」的格式（{fmt or '未知'}）无法按月份"
            f"「{period.text}」筛选；{available}"
        )

    # 仅年份
    if not min_value[:4] <= f"{period.year:04d}" <= max_value[:4]:
        raise PlanGenerationError(
            f"未识别到时间「{period.text}」：该年份不在数据范围内；{available}"
        )
    if granularity == "year":
        if time_column.dtype != "datetime" and fmt in {"YYYY", "YYYY年"}:
            value = f"{period.year}年" if fmt == "YYYY年" else f"{period.year:04d}"
            return FilterCondition(column=time_column.name, op="eq", value=value)
    elif granularity == "month" and time_column.dtype != "datetime":
        formatter = _MONTH_STORED_FORMATS.get(fmt)
        if formatter is not None:
            # 用 12 个月的枚举避免月份宽度不一致（如 2026/1、2026年12月）的排序问题
            return FilterCondition(
                column=time_column.name,
                op="in",
                value=[formatter(period.year, month) for month in range(1, 13)],
            )
    if granularity in {"month", "day", "week"} or time_column.dtype == "datetime":
        if time_column.dtype == "datetime" or fmt in {"datetime", "ISO_DATETIME", "YYYY-MM-DD"}:
            return FilterCondition(
                column=time_column.name,
                op="between",
                value=[f"{period.year:04d}-01-01", f"{period.year:04d}-12-31 23:59:59.999999"],
            )
        if fmt == "YYYYMMDD":
            return FilterCondition(
                column=time_column.name,
                op="between",
                value=[f"{period.year:04d}0101", f"{period.year:04d}1231"],
            )
    raise PlanGenerationError(
        f"时间列「{time_column.name}」的粒度/格式（{granularity}/{fmt or '未知'}）"
        f"无法按年份「{period.text}」筛选；{available}"
    )


def _month_range_filter(
    period: _AbsolutePeriod, time_column: ColumnInfo, fmt: str
) -> FilterCondition | None:
    """把「YYYY-MM」转成可比较的闭区间；仅支持字典序可靠的格式。"""
    if period.month is None:  # pragma: no cover - 调用方已保证
        return None
    low_date, high_date = _month_bounds(period.year, period.month)
    if time_column.dtype == "datetime" or fmt in {"datetime", "ISO_DATETIME", "YYYY-MM-DD"}:
        return FilterCondition(
            column=time_column.name,
            op="between",
            value=[low_date.isoformat(), f"{high_date.isoformat()} 23:59:59.999999"],
        )
    if fmt == "YYYYMMDD":
        low = f"{period.year:04d}{period.month:02d}01"
        high = f"{period.year:04d}{period.month:02d}{high_date.day:02d}"
        return FilterCondition(column=time_column.name, op="between", value=[low, high])
    if fmt == "excel_serial":
        return FilterCondition(
            column=time_column.name,
            op="between",
            value=[_excel_serial(low_date), _excel_serial(high_date)],
        )
    # YYYY/M/D、M/D/YYYY、中文年月日 等格式的日/月宽度不固定，
    # 字符串 BETWEEN 会误伤（如「11月9日」>「11月30日」），宁可给出可纠正提示。
    return None


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    next_month = date(year + (month == 12), month % 12 + 1, 1)
    return first, next_month - timedelta(days=1)


def _excel_serial(day: date) -> int:
    return (day - date(1899, 12, 30)).days


def _month_sequence(min_value: str, max_value: str) -> list[str]:
    try:
        start_year, start_month = (int(part) for part in min_value.split("-")[:2])
        end_year, end_month = (int(part) for part in max_value.split("-")[:2])
    except (TypeError, ValueError):
        return []
    periods: list[str] = []
    year, month = start_year, start_month
    while (year, month) <= (end_year, end_month) and len(periods) < 240:
        periods.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return periods


def _available_periods(time_column: ColumnInfo) -> str:
    """可纠正提示：列出画像中可用的时间范围/周期。"""
    temporal = time_column.temporal
    min_value = str(temporal.get("min") or "")
    max_value = str(temporal.get("max") or "")
    granularity = str(temporal.get("granularity") or "")
    count = temporal.get("period_count")
    if not min_value or not max_value:
        return "该时间列没有可用的时间范围"
    if granularity == "month":
        periods = _month_sequence(min_value, max_value)
        if periods and len(periods) <= 12:
            return f"可用周期：{'、'.join(periods)}"
        if periods:
            shown = "、".join(periods[-12:])
            total = count or len(periods)
            return f"可用周期：{shown} 等共 {total} 个周期（{min_value} ~ {max_value}）"
    label = {
        "year": "年",
        "month": "月",
        "day": "天",
        "week": "周",
        "quarter": "季度",
    }.get(granularity, granularity or "未知")
    return f"数据时间范围：{min_value} ~ {max_value}（{label}粒度，共 {count or '?'} 个周期）"


def _has_carry_hint(text: str, table: TableInfo | None = None) -> bool:
    """是否包含多轮承接措辞。

    「内」只在紧跟在枚举值/维度之后时才算承接（「渠道B内」「华东内」），
    不能用一个裸「内」去匹配「国内 / 内部 / 内容 / 以内」等普通词。
    """
    if any(hint in text for hint in _CARRY_HINTS):
        return True
    if table is None:
        return False
    if _INNER_CARRY.search(text):
        return True
    for match in re.finditer("内", text):
        # 「国内」「内部」「内容」等普通词不构成承接。
        if match.start() > 0 and text[match.start() - 1] == "国":
            continue
        if match.end() < len(text) and text[match.end()] in "部容":
            continue
        prefix = text[: match.start()]
        for column in table.columns:
            if not column.is_dimension or column.semantic_type != "categorical":
                continue
            tokens = (column.name, *column.synonyms, *(column.enum_values() or []))
            if any(_ends_with_value_prefix(prefix, token) for token in tokens if len(token) >= 2):
                return True
    return False


def _ends_with_value_prefix(prefix: str, token: str) -> bool:
    """``token`` 位于 ``prefix`` 末尾，或其后只隔 0~2 个值字符（如「渠道B」）。"""
    index = prefix.rfind(token)
    if index < 0:
        return False
    remainder = len(prefix) - (index + len(token))
    return 0 <= remainder <= 2


def _period_count(column: ColumnInfo | None) -> int:
    if column is None:
        return 0
    try:
        return int(column.temporal.get("period_count") or 0)
    except (TypeError, ValueError):
        return 0


def _granularity(column: ColumnInfo) -> str:
    return str(column.temporal.get("granularity") or "month")


def _aggregation_for(metric: ColumnInfo | None) -> str:
    """按 metric_kind 选择合法聚合：可加指标求和，均值/比率类取均值。"""
    if metric is not None and metric.metric_kind != "summable":
        return "avg"
    return "sum"


def _metric_alias(metric: MetricSpec) -> str:
    if metric.function == "count" and not metric.column:
        return "行数"
    return f"{metric.column}_{metric.function}"


def _mentioned(text: str, column: ColumnInfo) -> bool:
    return _mention_score(text, column) > 0


def _is_plausible_metric_name(name: str) -> bool:
    """正常业务列名才允许被模板自动选为指标（防文件内容变成分析目标）。"""
    text = str(name or "").strip()
    if not text or len(text) > _AUTO_METRIC_NAME_MAX:
        return False
    if any(ord(char) < 32 for char in text):
        return False
    return _INSTRUCTION_LIKE_NAME.search(text) is None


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


__all__ = [
    "GuidedTemplate",
    "TemplatePlanResult",
    "TemplatePlanner",
]
