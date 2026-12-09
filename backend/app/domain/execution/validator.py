"""计划校验：对照列画像拦截幻觉列名、非法枚举与类型不匹配。

校验发生在编译之前、执行之前；错误信息面向可纠正设计（可原样反馈
给 LLM 做一次修订重试），也会展示在计划预览面板中。
"""

from __future__ import annotations

import re
from typing import Any

from app.config import Settings
from app.domain.execution.plan import (
    AnalysisPlan,
    AnomalyDetectStep,
    AttributeStep,
    ComparePeriodStep,
    DrilldownStep,
    ExportStep,
    FilterCondition,
    FilterStep,
    GroupAggStep,
    LimitStep,
    MetricSpec,
    SortStep,
    TopNStep,
    step_summary,
)
from app.domain.execution.profile import ColumnInfo, DatasetProfile, TableInfo, normalize_name
from app.domain.execution.schema import advance_schema, metric_alias
from app.errors import PlanValidationError

_GRANULARITY_RANK = {"day": 1, "week": 2, "month": 3, "quarter": 4, "year": 5}
_FORMAT_PATTERNS: dict[str, re.Pattern[str]] = {
    "YYYY-MM": re.compile(r"^\d{4}-\d{2}$"),
    "YYYY/M": re.compile(r"^\d{4}/\d{1,2}$"),
    "中文年月": re.compile(r"^\d{4}年\d{1,2}月$"),
    "YYYY-MM-DD": re.compile(r"^\d{4}-\d{2}-\d{2}$"),
    "YYYY/M/D": re.compile(r"^\d{4}/\d{1,2}/\d{1,2}$"),
    "中文年月日": re.compile(r"^\d{4}年\d{1,2}月\d{1,2}日$"),
    "YYYYMMDD": re.compile(r"^\d{8}$"),
    "YYYYMM": re.compile(r"^\d{6}$"),
    "YYYY": re.compile(r"^\d{4}$"),
    "YYYY年": re.compile(r"^\d{4}年?$"),
}


class _ErrorCollector:
    def __init__(self) -> None:
        self.errors: list[dict[str, Any]] = []

    def add(
        self,
        code: str,
        message: str,
        *,
        step_id: str | None = None,
        column: str | None = None,
        **extra: Any,
    ) -> None:
        if len(self.errors) >= 30:
            return
        item: dict[str, Any] = {
            "code": code,
            "message": message,
            "step_id": step_id,
            "column": column,
        }
        item.update(extra)
        self.errors.append(item)


class PlanValidator:
    """白名单计划 + 列画像 → 通过 / 可纠正的错误列表。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ------------------------------------------------------------------
    # 入口
    # ------------------------------------------------------------------
    def validate(self, plan: AnalysisPlan, dataset: DatasetProfile) -> None:
        errors = _ErrorCollector()
        if len(plan.steps) > self.settings.max_plan_steps:
            raise PlanValidationError(
                f"分析计划步骤过多（{len(plan.steps)} > {self.settings.max_plan_steps}）",
                details={"errors": []},
            )

        seen_ids: set[str] = set()
        for step in plan.steps:
            if step.id in seen_ids:
                errors.add(
                    "DUPLICATE_STEP_ID",
                    f"步骤 id「{step.id}」重复",
                    step_id=step.id,
                )
            seen_ids.add(step.id)

        table, table_error = dataset.resolve_table(plan.table)
        if table is None:
            raise PlanValidationError(
                table_error or "无法定位分析对象表",
                details={"errors": [{"code": "UNKNOWN_TABLE", "message": table_error}]},
            )

        schema: list[str] = [column.name for column in table.columns]
        base_schema: list[str] = list(schema)  # 明细数据（筛选后、聚合前）的列
        aggregated = False
        # 已应用的等值/枚举时间筛选：筛选后周期数（同列取最小上界）。
        # 归因/异动需要至少 2 个周期才能构成对照；继承「上月」等时间筛选后
        # 只剩 1 个周期时，上一周期为空，整期值会被误当成变化额。
        filtered_periods: dict[str, int] = {}
        for step in plan.steps:
            if isinstance(step, ComparePeriodStep | AnomalyDetectStep | AttributeStep):
                # 周期对比/异动/归因都基于明细数据，不复用上一个聚合步骤的输出
                if aggregated:
                    errors.add(
                        "STEP_ORDER",
                        f"「{step_summary(step)}」需要明细数据，不能接在聚合步骤之后",
                        step_id=step.id,
                    )
                target_schema = base_schema
                explicit_periods = isinstance(step, ComparePeriodStep | AttributeStep) and (
                    step.current is not None or step.previous is not None
                )
                if not explicit_periods:
                    self._validate_filtered_history(step, table, filtered_periods, errors)
            else:
                target_schema = schema
            self._validate_step(step, table, target_schema, errors)
            if isinstance(step, FilterStep):
                self._track_filtered_periods(step.condition, table, filtered_periods)
            if isinstance(step, GroupAggStep | DrilldownStep):
                aggregated = True
            schema = advance_schema(step, schema)

        if errors.errors:
            first = errors.errors[0]["message"]
            raise PlanValidationError(f"计划校验未通过：{first}", details={"errors": errors.errors})

    # ------------------------------------------------------------------
    # 单步校验
    # ------------------------------------------------------------------
    def _validate_step(
        self,
        step: Any,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        if isinstance(step, FilterStep):
            self._validate_condition(step.condition, step.id, table, schema, errors)
        elif isinstance(step, GroupAggStep):
            self._validate_group_agg(step, table, schema, errors)
        elif isinstance(step, ComparePeriodStep):
            self._validate_compare(step, table, schema, errors)
        elif isinstance(step, AnomalyDetectStep):
            self._validate_anomaly(step, table, schema, errors)
        elif isinstance(step, AttributeStep):
            self._validate_attribute(step, table, schema, errors)
        elif isinstance(step, DrilldownStep):
            self._validate_drilldown(step, table, schema, errors)
        elif isinstance(step, SortStep):
            self._validate_sort(step, schema, errors)
        elif isinstance(step, TopNStep):
            self._validate_top_n(step, schema, errors)
        elif isinstance(step, LimitStep):
            self._validate_limit(step, errors)
        elif isinstance(step, ExportStep):
            self._validate_export(step, table, schema, errors)
        else:  # pragma: no cover - 联合类型已穷举，防御性兜底
            errors.add(
                "UNSUPPORTED_STEP",
                f"不支持的步骤类型：{getattr(step, 'type', '?')}",
                step_id=getattr(step, "id", None),
            )

    # -- group_agg ------------------------------------------------------
    def _validate_group_agg(
        self,
        step: GroupAggStep,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        dimensions: list[str] = []
        for name in step.dimensions:
            column = self._resolve(name, step.id, table, schema, errors)
            if column is None:
                continue
            if not column.is_dimension:
                errors.add(
                    "INVALID_DIMENSION",
                    f"「{column.name}」是{_semantic_label(column)}，不适合作为分组维度",
                    step_id=step.id,
                    column=column.name,
                )
                continue
            if column.name in dimensions:
                errors.add(
                    "DUPLICATE_DIMENSION",
                    f"分组维度「{column.name}」重复",
                    step_id=step.id,
                    column=column.name,
                )
                continue
            dimensions.append(column.name)

        aliases: set[str] = set(dimensions)
        for metric in step.metrics:
            column = self._validate_metric(metric, step.id, table, schema, errors)
            alias = metric_alias(metric)
            if alias in aliases:
                errors.add(
                    "DUPLICATE_ALIAS",
                    f"指标别名「{alias}」重复",
                    step_id=step.id,
                    column=metric.column,
                )
            aliases.add(alias)
            if column is None:
                continue

    # -- compare_period / anomaly_detect --------------------------------
    def _validate_compare(
        self,
        step: ComparePeriodStep,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        self._validate_metric_column(step.metric, step.aggregation, step.id, table, schema, errors)
        self._validate_time_column(
            step.time_column,
            step.granularity,
            step.id,
            table,
            schema,
            errors,
            require_history=True,
        )
        self._validate_periods(
            step.current, step.previous, step.time_column, step.id, table, errors
        )

    def _validate_anomaly(
        self,
        step: AnomalyDetectStep,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        self._validate_metric_column(step.metric, step.aggregation, step.id, table, schema, errors)
        self._validate_time_column(
            step.time_column,
            step.granularity,
            step.id,
            table,
            schema,
            errors,
            require_history=True,
        )
        if step.threshold is not None and step.method == "ratio" and step.threshold > 1:
            errors.add(
                "INVALID_PARAM",
                f"环比阈值应在 0~1 之间（当前 {step.threshold}）",
                step_id=step.id,
            )
        if step.threshold is not None and step.method in {"zscore", "mad"} and step.threshold <= 1:
            label = "z-score" if step.method == "zscore" else "稳健 MAD"
            errors.add(
                "INVALID_PARAM",
                f"{label} 阈值应为标准差倍数（通常 2~3.5，当前 {step.threshold}）；"
                "可省略 threshold 使用默认值",
                step_id=step.id,
            )

    def _validate_attribute(
        self,
        step: AttributeStep,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        column = self._validate_metric_column(
            step.metric, step.aggregation, step.id, table, schema, errors
        )
        if column is not None and step.aggregation == "sum" and column.metric_kind != "summable":
            errors.add(
                "METRIC_NOT_ADDITIVE",
                (
                    f"「{column.name}」的指标类型是 {column.metric_kind}，贡献度分解仅对可加指标"
                    "（summable）成立；请改用可加口径（如金额/数量）"
                ),
                step_id=step.id,
                column=column.name,
            )
        self._validate_time_column(
            step.time_column,
            step.granularity,
            step.id,
            table,
            schema,
            errors,
            require_history=True,
        )
        self._validate_periods(
            step.current, step.previous, step.time_column, step.id, table, errors
        )
        for name in step.dimensions:
            dim = self._resolve(name, step.id, table, schema, errors)
            if dim is None:
                continue
            if not dim.is_dimension:
                errors.add(
                    "INVALID_DIMENSION",
                    f"「{dim.name}」不适合作为拆解维度",
                    step_id=step.id,
                    column=dim.name,
                )

    # -- drilldown / export / shaping -----------------------------------
    def _validate_drilldown(
        self,
        step: DrilldownStep,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        for name in step.dimensions:
            dim = self._resolve(name, step.id, table, schema, errors)
            if dim is not None and not dim.is_dimension:
                errors.add(
                    "INVALID_DIMENSION",
                    f"「{dim.name}」不适合作为下钻维度",
                    step_id=step.id,
                    column=dim.name,
                )
        if step.metric is not None:
            metric = self._resolve(step.metric, step.id, table, schema, errors)
            if metric is not None and not metric.is_numeric:
                errors.add(
                    "TYPE_MISMATCH",
                    f"下钻指标「{metric.name}」不是数值列",
                    step_id=step.id,
                    column=metric.name,
                )
        for condition in step.filters:
            self._validate_condition(condition, step.id, table, schema, errors)

    def _validate_sort(self, step: SortStep, schema: list[str], errors: _ErrorCollector) -> None:
        if step.column is None:
            if not schema:
                errors.add("INVALID_PARAM", "排序步骤没有可用的列", step_id=step.id)
            return
        if not _schema_contains(schema, step.column):
            errors.add(
                "UNKNOWN_COLUMN",
                f"排序使用的列「{step.column}」不在上游结果中；可用列：{'、'.join(schema)}",
                step_id=step.id,
                column=step.column,
            )

    def _validate_top_n(self, step: TopNStep, schema: list[str], errors: _ErrorCollector) -> None:
        if step.column is not None and not _schema_contains(schema, step.column):
            errors.add(
                "UNKNOWN_COLUMN",
                f"top_n 使用的列「{step.column}」不在上游结果中；可用列：{'、'.join(schema)}",
                step_id=step.id,
                column=step.column,
            )
        if not schema:
            errors.add("INVALID_PARAM", "top_n 步骤没有可用的列", step_id=step.id)

    def _validate_limit(self, step: LimitStep, errors: _ErrorCollector) -> None:
        if step.n > 1000:
            errors.add("INVALID_PARAM", "limit 不能超过 1000", step_id=step.id)

    def _validate_export(
        self,
        step: ExportStep,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        for name in step.columns:
            if not _schema_contains(schema, name):
                errors.add(
                    "UNKNOWN_COLUMN",
                    f"导出列「{name}」不在上游结果中；可用列：{'、'.join(schema)}",
                    step_id=step.id,
                    column=name,
                )
        for condition in step.filters:
            self._validate_condition(condition, step.id, table, schema, errors)

    # ------------------------------------------------------------------
    # 指标 / 时间 / 筛选校验
    # ------------------------------------------------------------------
    def _validate_metric(
        self,
        metric: MetricSpec,
        step_id: str,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> ColumnInfo | None:
        if metric.function == "count" and metric.column is None:
            return None
        if metric.column is None:
            errors.add(
                "INVALID_PARAM",
                f"{metric.function} 聚合必须指定指标列",
                step_id=step_id,
            )
            return None
        column = self._resolve(metric.column, step_id, table, schema, errors)
        if column is None:
            return None
        self._check_metric_compatibility(
            column, metric.function, step_id, errors, alias=metric.alias
        )
        return column

    def _validate_metric_column(
        self,
        name: str,
        aggregation: str,
        step_id: str,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> ColumnInfo | None:
        column = self._resolve(name, step_id, table, schema, errors)
        if column is None:
            return None
        if not column.is_numeric:
            errors.add(
                "TYPE_MISMATCH",
                f"「{column.name}」不是数值指标，不能做{_agg_label(aggregation)}分析",
                step_id=step_id,
                column=column.name,
            )
            return column
        if aggregation == "sum" and column.metric_kind != "summable":
            errors.add(
                "METRIC_NOT_ADDITIVE",
                (
                    f"「{column.name}」的指标类型是 {column.metric_kind}，不支持求和；"
                    "请改用 avg 或可加指标"
                ),
                step_id=step_id,
                column=column.name,
            )
        return column

    def _check_metric_compatibility(
        self,
        column: ColumnInfo,
        function: str,
        step_id: str,
        errors: _ErrorCollector,
        *,
        alias: str | None,
    ) -> None:
        if function in {"sum", "avg"}:
            if not column.is_numeric:
                errors.add(
                    "TYPE_MISMATCH",
                    f"「{column.name}」不是数值列，不能做 {function}",
                    step_id=step_id,
                    column=column.name,
                )
                return
            if function == "sum" and column.metric_kind != "summable":
                errors.add(
                    "METRIC_NOT_ADDITIVE",
                    (f"「{column.name}」的指标类型是 {column.metric_kind}，不支持求和；请改用 avg"),
                    step_id=step_id,
                    column=column.name,
                )
        elif function in {"max", "min"} and not (column.is_numeric or column.is_temporal):
            errors.add(
                "TYPE_MISMATCH",
                f"「{column.name}」不是数值/时间列，不能做 {function}",
                step_id=step_id,
                column=column.name,
            )
        if alias is not None and not str(alias).strip():
            errors.add("INVALID_ALIAS", "指标别名不能为空", step_id=step_id)

    def _validate_time_column(
        self,
        name: str,
        granularity: str,
        step_id: str,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
        *,
        require_history: bool = False,
    ) -> ColumnInfo | None:
        column = self._resolve(name, step_id, table, schema, errors)
        if column is None:
            return None
        if not column.is_temporal:
            errors.add(
                "TYPE_MISMATCH",
                f"「{column.name}」不是时间列，无法做周期对比/异动检测",
                step_id=step_id,
                column=column.name,
            )
            return column
        if require_history:
            period_count = int(column.temporal.get("period_count") or 0)
            if 0 < period_count < 2:
                errors.add(
                    "INSUFFICIENT_PERIODS",
                    (
                        f"「{column.name}」只有 {period_count} 个周期，无法做时间异动；"
                        "该文件缺少历史周期，请改用截面分布分析（按维度分组汇总）"
                    ),
                    step_id=step_id,
                    column=column.name,
                )
        stored = str(column.temporal.get("granularity") or "")
        if (
            stored in _GRANULARITY_RANK
            and granularity in _GRANULARITY_RANK
            and _GRANULARITY_RANK[granularity] < _GRANULARITY_RANK[stored]
        ):
            errors.add(
                "INVALID_GRANULARITY",
                (
                    f"「{column.name}」的粒度是{_granularity_label(stored)}，"
                    f"无法按{_granularity_label(granularity)}分析；请改用更粗粒度"
                ),
                step_id=step_id,
                column=column.name,
            )
        return column

    def _validate_periods(
        self,
        current: str | None,
        previous: str | None,
        time_column: str,
        step_id: str,
        table: TableInfo,
        errors: _ErrorCollector,
    ) -> None:
        if (current is None) != (previous is None):
            errors.add(
                "INVALID_PERIOD",
                "current 与 previous 必须同时提供或同时省略",
                step_id=step_id,
                column=time_column,
            )
            return
        if current is None:
            return
        column, _ = table.resolve_column(time_column)
        if column is None:
            return
        for value in (current, previous):
            problem = _period_problem(str(value), column)
            if problem:
                errors.add(
                    "INVALID_PERIOD",
                    f"周期值「{value}」{problem}",
                    step_id=step_id,
                    column=column.name,
                )

    def _validate_filtered_history(
        self,
        step: ComparePeriodStep | AnomalyDetectStep | AttributeStep,
        table: TableInfo,
        filtered_periods: dict[str, int],
        errors: _ErrorCollector,
    ) -> None:
        """时间筛选后周期 <2：禁止生成「变化」结论（整期值不是变化额）。"""
        column, _ = table.resolve_column(step.time_column)
        if column is None:
            return
        periods = filtered_periods.get(column.name)
        if periods is None or periods >= 2:
            return
        errors.add(
            "INSUFFICIENT_PERIODS",
            (
                f"「{column.name}」已被筛选为 {periods} 个周期，无法构成时间对比；"
                "请移除该时间筛选（归因需要至少 2 个周期），或改用截面分布分析"
            ),
            step_id=step.id,
            column=column.name,
        )

    @staticmethod
    def _track_filtered_periods(
        condition: FilterCondition,
        table: TableInfo,
        filtered_periods: dict[str, int],
    ) -> None:
        column, _ = table.resolve_column(condition.column)
        if column is None or not column.is_temporal:
            return
        if condition.op == "eq":
            count = 1
        elif condition.op == "in" and isinstance(condition.value, (list, tuple)):
            count = len(condition.value)
        else:  # between/gt/lt 无法确定精确周期数，不做误判
            return
        current = filtered_periods.get(column.name)
        filtered_periods[column.name] = count if current is None else min(current, count)

    def _validate_condition(
        self,
        condition: FilterCondition,
        step_id: str,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> None:
        column = self._resolve(condition.column, step_id, table, schema, errors)
        if column is None:
            return
        value = condition.value
        op = condition.op
        if op == "in":
            if not isinstance(value, (list, tuple)) or not value:
                errors.add(
                    "INVALID_PARAM",
                    "in 筛选的 value 必须是非空数组",
                    step_id=step_id,
                    column=column.name,
                )
                return
            self._check_enum_values(list(value), column, step_id, errors)
            return
        if op == "between":
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                errors.add(
                    "INVALID_PARAM",
                    "between 筛选的 value 必须是两个元素的数组",
                    step_id=step_id,
                    column=column.name,
                )
                return
            self._check_scalar_type(value[0], column, step_id, errors)
            self._check_scalar_type(value[1], column, step_id, errors)
            return
        self._check_scalar_type(value, column, step_id, errors)
        self._check_enum_values([value], column, step_id, errors)

    def _check_scalar_type(
        self,
        value: Any,
        column: ColumnInfo,
        step_id: str,
        errors: _ErrorCollector,
    ) -> None:
        if value is None:
            errors.add("INVALID_PARAM", f"筛选值不能为空（列「{column.name}」）", step_id=step_id)
            return
        if column.dtype in {"int", "float"}:
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                errors.add(
                    "TYPE_MISMATCH",
                    f"列「{column.name}」是数值列，筛选值必须是数字",
                    step_id=step_id,
                    column=column.name,
                )
                return
            if isinstance(value, str):
                try:
                    float(value)
                except ValueError:
                    errors.add(
                        "TYPE_MISMATCH",
                        f"列「{column.name}」是数值列，筛选值「{value}」不是合法数字",
                        step_id=step_id,
                        column=column.name,
                    )
        elif column.dtype == "bool" and not isinstance(value, (bool, str)):
            errors.add(
                "TYPE_MISMATCH",
                f"列「{column.name}」是布尔列，筛选值必须是 true/false",
                step_id=step_id,
                column=column.name,
            )

    def _check_enum_values(
        self,
        values: list[Any],
        column: ColumnInfo,
        step_id: str,
        errors: _ErrorCollector,
    ) -> None:
        if column.semantic_type == "temporal":
            for value in values:
                if value is None:
                    continue
                problem = _period_problem(str(value), column)
                if problem:
                    errors.add(
                        "INVALID_ENUM",
                        f"时间列「{column.name}」的取值「{value}」{problem}",
                        step_id=step_id,
                        column=column.name,
                    )
            return
        if column.semantic_type != "categorical":
            return
        allowed = column.enum_values()
        if allowed is None:
            return
        allowed_set = set(allowed)
        for value in values:
            if value is None:
                continue
            if str(value) not in allowed_set:
                errors.add(
                    "INVALID_ENUM",
                    (
                        f"列「{column.name}」不存在取值「{value}」；合法取值示例："
                        f"{'、'.join(allowed[:10])}"
                    ),
                    step_id=step_id,
                    column=column.name,
                    allowed_values=allowed[:20],
                )

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _resolve(
        self,
        name: str,
        step_id: str,
        table: TableInfo,
        schema: list[str],
        errors: _ErrorCollector,
    ) -> ColumnInfo | None:
        column, message = table.resolve_column(name)
        if column is None:
            errors.add("UNKNOWN_COLUMN", str(message), step_id=step_id, column=name)
            return None
        if not _schema_contains(schema, column.name):
            errors.add(
                "UNKNOWN_COLUMN",
                (
                    f"列「{column.name}」不在步骤「{step_id}」的上游结果中；"
                    f"可用列：{'、'.join(schema)}"
                ),
                step_id=step_id,
                column=column.name,
            )
            return None
        return column


def _schema_contains(schema: list[str], name: str) -> bool:
    text = str(name).strip()
    if text in schema:
        return True
    normalized = normalize_name(text)
    return any(normalize_name(item) == normalized for item in schema)


def _semantic_label(column: ColumnInfo) -> str:
    return {
        "metric": "指标列",
        "numeric": "数值列",
        "text": "自由文本列",
        "id": "标识列",
        "temporal": "时间列",
        "categorical": "类别列",
    }.get(column.semantic_type, "指标列")


def _agg_label(aggregation: str) -> str:
    return {"sum": "求和", "avg": "均值", "count": "计数", "max": "最大", "min": "最小"}.get(
        aggregation, aggregation
    )


def _granularity_label(granularity: str) -> str:
    return {"day": "日", "week": "周", "month": "月", "quarter": "季", "year": "年"}.get(
        granularity, granularity
    )


def _period_problem(value: str, column: ColumnInfo) -> str | None:
    """时间列取值与画像格式不匹配时返回可读原因。"""
    temporal = column.temporal
    fmt = str(temporal.get("format") or "")
    if column.dtype == "datetime":
        return None
    if fmt in _FORMAT_PATTERNS and not _FORMAT_PATTERNS[fmt].match(value):
        return f"不符合该列的时间格式 {fmt}"
    if fmt == "excel_serial":
        try:
            float(value)
        except ValueError:
            return "不是合法的 Excel 序列号"
    if fmt in {"YYYY-MM", "YYYY/M", "中文年月"} and not re.search(r"(\d{4}).*?(\d{1,2})", value):
        return f"不符合该列的时间格式 {fmt}"
    return None


__all__ = ["PlanValidator", "step_summary"]
