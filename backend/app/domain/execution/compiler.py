"""确定性编译器：分析计划 → DuckDB SQL[]（架构文档 2.3）。

编译器是纯函数：同样的计划 + 列画像必然得到同样的 SQL。每个步骤都编译成
一条**自包含** SQL（包含截至该步的完整 CTE 链），因此：

- 轨迹里每条 SQL 都能独立回放/审计；
- 结果缓存以 ``plan_hash`` 为键，重放结果确定；
- 任何步骤失败时，先前步骤的 SQL 与结果仍可单独检查。
"""

from __future__ import annotations

from typing import Any

from app.config import Settings
from app.domain.execution.plan import (
    AnalysisPlan,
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
from app.domain.execution.profile import ColumnInfo, DatasetProfile, TableInfo, table_reference
from app.domain.execution.schema import advance_schema, drilldown_alias, metric_alias
from app.domain.execution.sql import (
    filter_condition_sql,
    quote_ident,
    quote_literal,
    temporal_expression,
)
from app.errors import PlanValidationError

_AGG_FUNCTIONS = {"sum": "SUM", "avg": "AVG", "count": "COUNT", "max": "MAX", "min": "MIN"}

# 稳健 z 分数的修正系数（与 insight.statistics.robust_zscore 保持同一公式）
_MAD_TO_SIGMA = 0.6744897501960817


class PlanCompiler:
    """把已通过校验的计划编译为逐步 SQL。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def compile(self, plan: AnalysisPlan, dataset: DatasetProfile) -> list[str]:
        table, error = dataset.resolve_table(plan.table)
        if table is None:  # 校验应先于编译，防御性兜底
            raise PlanValidationError(error or "无法定位分析对象表")

        schema: list[str] = [column.name for column in table.columns]
        ctes: list[str] = []
        sqls: list[str] = []
        base_relation = table_reference(table)  # 明细数据（筛选后、聚合前）的最新来源
        previous = base_relation
        for index, step in enumerate(plan.steps):
            # 周期对比/异动/归因基于明细数据：它们可以共用同一份筛选结果，
            # 而不是把上一个分析步骤的聚合输出当输入（架构文档 2.12 的两步计划）。
            source = (
                base_relation
                if isinstance(step, ComparePeriodStep | AnomalyDetectStep | AttributeStep)
                else previous
            )
            body = self._compile_step(step, source, table, schema)
            cte_name = f"step_{index + 1}"
            ctes.append(f"{cte_name} AS (\n{_indent(body)}\n)")
            schema = advance_schema(step, schema)
            if isinstance(step, FilterStep | SortStep | TopNStep | LimitStep):
                base_relation = cte_name
            previous = cte_name
            sql = "WITH\n" + ",\n".join(ctes) + f"\nSELECT * FROM {cte_name}"
            sqls.append(sql)
        return sqls

    # ------------------------------------------------------------------
    # 步骤分派
    # ------------------------------------------------------------------
    def _compile_step(
        self,
        step: Any,
        previous: str,
        table: TableInfo,
        schema: list[str],
    ) -> str:
        if isinstance(step, FilterStep):
            return self._compile_filter(step, previous, table)
        if isinstance(step, GroupAggStep):
            return self._compile_group_agg(step, previous, table)
        if isinstance(step, ComparePeriodStep):
            return self._compile_compare(step, previous, table)
        if isinstance(step, AnomalyDetectStep):
            return self._compile_anomaly(step, previous, table)
        if isinstance(step, AttributeStep):
            return self._compile_attribute(step, previous, table)
        if isinstance(step, DrilldownStep):
            return self._compile_drilldown(step, previous, table)
        if isinstance(step, SortStep):
            return self._compile_sort(step, previous, schema)
        if isinstance(step, TopNStep):
            return self._compile_top_n(step, previous, schema)
        if isinstance(step, LimitStep):
            return f"SELECT * FROM {previous}\nLIMIT {step.n}"
        if isinstance(step, ExportStep):
            return self._compile_export(step, previous, table)
        raise PlanValidationError(f"不支持的步骤类型：{getattr(step, 'type', '?')}")

    # ------------------------------------------------------------------
    # filter / group_agg
    # ------------------------------------------------------------------
    def _compile_filter(self, step: FilterStep, previous: str, table: TableInfo) -> str:
        column = self._column(step.condition.column, table)
        condition = filter_condition_sql(
            column.name, step.condition.op, step.condition.value, dtype=column.dtype
        )
        return f"SELECT * FROM {previous}\nWHERE {condition}"

    def _compile_group_agg(self, step: GroupAggStep, previous: str, table: TableInfo) -> str:
        dimensions = []
        for name in step.dimensions:
            column = self._column(name, table)
            expression = quote_ident(column.name)
            if column.name != name:
                # 同义词/归一化列名：按计划中的名字输出，保证下游 sort/top_n 引用的列名一致
                expression += f" AS {quote_ident(name)}"
            dimensions.append(expression)
        metrics = [
            f"{_aggregate_sql(metric, table)} AS {quote_ident(metric_alias(metric))}"
            for metric in step.metrics
        ]
        select_parts = [*dimensions, *metrics]
        if not select_parts:  # pragma: no cover - DSL 已要求至少一个指标
            raise PlanValidationError("group_agg 至少需要一个维度或指标")
        sql = "SELECT " + ", ".join(select_parts) + f"\nFROM {previous}"
        if dimensions:
            sql += "\nGROUP BY " + ", ".join(str(index + 1) for index in range(len(dimensions)))
            sql += "\nORDER BY " + ", ".join(str(index + 1) for index in range(len(dimensions)))
        return sql

    # ------------------------------------------------------------------
    # compare_period
    # ------------------------------------------------------------------
    def _compile_compare(self, step: ComparePeriodStep, previous: str, table: TableInfo) -> str:
        time_column = self._column(step.time_column, table)
        time_expr = temporal_expression(
            time_column.name,
            dtype=time_column.dtype,
            temporal_format=_temporal_format(time_column),
            granularity=step.granularity,
        )
        aggregate = _aggregate_column_sql(step.aggregation, step.metric, table)
        if step.current is not None and step.previous is not None:
            period_filter = (
                f'"__period" IN ({quote_literal(step.current)}, {quote_literal(step.previous)})'
            )
            current_predicate = f'"__p" = {quote_literal(step.current)}'
            previous_predicate = f'"__p" = {quote_literal(step.previous)}'
        else:
            period_filter = ""
            current_predicate = '"__rn" = 1'
            previous_predicate = '"__rn" = 2'

        where = f"\n  WHERE {period_filter}" if period_filter else ""
        return f"""WITH base AS (
  SELECT *, {time_expr} AS "__period" FROM {previous}
),
agg AS (
  SELECT "__period" AS "__p", {aggregate} AS "__v" FROM base{where}
  GROUP BY 1
),
ranked AS (
  SELECT *, row_number() OVER (ORDER BY "__p" DESC NULLS LAST) AS "__rn" FROM agg
),
cur AS (
  SELECT "__p" AS "current_period", "__v" AS "current_value" FROM ranked WHERE {current_predicate}
),
prev_period AS (
  SELECT "__p" AS "previous_period", "__v" AS "previous_value"
  FROM ranked WHERE {previous_predicate}
)
SELECT "current_period", "current_value", "previous_period", "previous_value",
       "current_value" - "previous_value" AS "delta",
       CASE WHEN "previous_value" = 0 THEN NULL
            ELSE ("current_value" - "previous_value") / abs("previous_value") END AS "change_rate"
FROM cur CROSS JOIN prev_period"""

    # ------------------------------------------------------------------
    # anomaly_detect
    # ------------------------------------------------------------------
    def _compile_anomaly(self, step: AnomalyDetectStep, previous: str, table: TableInfo) -> str:
        time_column = self._column(step.time_column, table)
        time_expr = temporal_expression(
            time_column.name,
            dtype=time_column.dtype,
            temporal_format=_temporal_format(time_column),
            granularity=step.granularity,
        )
        aggregate = _aggregate_column_sql(step.aggregation, step.metric, table)
        threshold = self._anomaly_threshold(step)
        if step.method == "ratio":
            anomaly_condition = f'abs(coalesce("change_rate", 0)) >= {float(threshold)}'
        elif step.method == "zscore":
            anomaly_condition = f'abs(coalesce("zscore", 0)) >= {float(threshold)}'
        else:  # mad：稳健 z 分数（对离群点与偏态更稳健）
            anomaly_condition = f'abs(coalesce("mad_score", 0)) >= {float(threshold)}'
        min_periods = self.settings.anomaly_significance_min_periods
        mad_threshold = self.settings.anomaly_mad_threshold
        return f"""WITH base AS (
  SELECT *, {time_expr} AS "__period" FROM {previous}
),
agg AS (
  SELECT "__period" AS "__p", {aggregate} AS "__v" FROM base
  GROUP BY 1
),
stats AS (
  SELECT *, median("__v") OVER () AS "__median" FROM agg
),
mad_calc AS (
  SELECT *, median(abs("__v" - "__median")) OVER () AS "__mad" FROM stats
),
series AS (
  SELECT "__p", "__v", "__median", "__mad",
         lag("__v") OVER (ORDER BY "__p") AS "previous_value",
         "__v" - lag("__v") OVER (ORDER BY "__p") AS "delta",
         CASE WHEN lag("__v") OVER (ORDER BY "__p") = 0 THEN NULL
              ELSE ("__v" - lag("__v") OVER (ORDER BY "__p"))
                   / abs(lag("__v") OVER (ORDER BY "__p")) END AS "change_rate",
         ("__v" - avg("__v") OVER ()) / nullif(stddev_samp("__v") OVER (), 0) AS "zscore",
         {_MAD_TO_SIGMA} * ("__v" - "__median") / nullif("__mad", 0) AS "mad_score",
         count(*) OVER () AS "__period_count"
  FROM mad_calc
)
SELECT "__p" AS "period", "__v" AS "value", "previous_value", "delta", "change_rate", "zscore",
       "mad_score", "__period_count" AS "period_count",
       CASE WHEN "__period_count" >= {min_periods}
            THEN abs(coalesce("mad_score", "zscore", 0)) >= {float(mad_threshold)}
            ELSE NULL END AS "is_significant",
       CASE WHEN "previous_value" IS NULL THEN FALSE ELSE {anomaly_condition} END AS "is_anomaly"
FROM series
ORDER BY "period"
"""

    def _anomaly_threshold(self, step: AnomalyDetectStep) -> float:
        """步骤显式阈值优先；否则按 method 使用服务端默认（5% / 2σ / 3.5）。"""
        if step.threshold is not None:
            return float(step.threshold)
        if step.method == "zscore":
            return float(self.settings.anomaly_zscore_threshold)
        if step.method == "mad":
            return float(self.settings.anomaly_mad_threshold)
        return float(self.settings.anomaly_ratio_threshold)

    # ------------------------------------------------------------------
    # attribute（贡献度分解）
    # ------------------------------------------------------------------
    def _compile_attribute(self, step: AttributeStep, previous: str, table: TableInfo) -> str:
        time_column = self._column(step.time_column, table)
        time_expr = temporal_expression(
            time_column.name,
            dtype=time_column.dtype,
            temporal_format=_temporal_format(time_column),
            granularity=step.granularity,
        )
        aggregate = _aggregate_column_sql(step.aggregation, step.metric, table)
        if step.current is not None and step.previous is not None:
            current_expr = quote_literal(step.current)
            previous_expr = quote_literal(step.previous)
            period_filter = f'\n  WHERE "__period" IN ({current_expr}, {previous_expr})'
            ranked_cte = ""
        else:
            current_expr = '(SELECT "__p" FROM ranked WHERE "__rn" = 1)'
            previous_expr = '(SELECT "__p" FROM ranked WHERE "__rn" = 2)'
            period_filter = ""
            ranked_cte = """
ranked AS (
  SELECT "__period" AS "__p",
         row_number() OVER (ORDER BY "__period" DESC NULLS LAST) AS "__rn"
  FROM (SELECT DISTINCT "__period" FROM base) AS periods
),"""

        cte_parts: list[str] = []
        union_parts: list[str] = []
        for index, dimension in enumerate(step.dimensions):
            dimension_column = self._column(dimension, table)
            dim_q = quote_ident(dimension_column.name)
            dim_literal = quote_literal(dimension_column.name)
            cte_parts.append(
                f"""dim_cur_{index} AS (
  SELECT {dim_literal} AS "dimension", {dim_q} AS "member", {aggregate} AS "current_value"
  FROM base WHERE "__period" = {current_expr}
  GROUP BY 2
),
dim_prev_{index} AS (
  SELECT {dim_literal} AS "dimension", {dim_q} AS "member", {aggregate} AS "previous_value"
  FROM base WHERE "__period" = {previous_expr}
  GROUP BY 2
),
dim_delta_{index} AS (
  SELECT COALESCE(c."dimension", p."dimension") AS "dimension",
         COALESCE(c."member", p."member") AS "member",
         COALESCE(c."current_value", 0) AS "current_value",
         COALESCE(p."previous_value", 0) AS "previous_value",
         COALESCE(c."current_value", 0) - COALESCE(p."previous_value", 0) AS "delta"
  FROM dim_cur_{index} AS c
  FULL OUTER JOIN dim_prev_{index} AS p ON c."member" = p."member"
)"""
            )
            union_parts.append(f"SELECT * FROM dim_delta_{index}")

        ctes = "\n,\n".join(cte_parts)
        unioned = "\nUNION ALL\n".join(union_parts)
        # top_k 截断会把尾部成员丢掉，导致 ΣΔ_i ≠ dimension_delta、瀑布图与
        # 证据表无法对账；这里为被截断成员补一行「其他」汇总桶，保证输出
        # 成员可加性恒等成立。period_count 是**筛选后**的周期数，供 insight
        # 发现「继承时间筛选后只剩 1 个周期」的虚假变化。
        return f"""WITH base AS (
  SELECT *, {time_expr} AS "__period" FROM {previous}{period_filter}
),
{ranked_cte}
{ctes},
unioned AS (
{_indent(unioned, 2)}
),
scored AS (
  SELECT *,
         "delta" / NULLIF(SUM(abs("delta")) OVER (PARTITION BY "dimension"), 0) AS "contribution",
         SUM("delta") OVER (PARTITION BY "dimension") AS "dimension_delta",
         SUM(abs("delta")) OVER (PARTITION BY "dimension") AS "dimension_gross",
         row_number() OVER (
           PARTITION BY "dimension" ORDER BY abs("delta") DESC NULLS LAST
         ) AS "__rank",
         "__period_count"
  FROM unioned
  CROSS JOIN (
    SELECT count(DISTINCT "__period") AS "__period_count" FROM base
  ) AS "__periods"
),
final AS (
  SELECT "dimension", "member", "current_value", "previous_value", "delta",
         "contribution", "dimension_delta", "dimension_gross", "__period_count"
  FROM scored
  WHERE "__rank" <= {step.top_k}
  UNION ALL
  SELECT "dimension", '其他' AS "member",
         SUM("current_value") AS "current_value",
         SUM("previous_value") AS "previous_value",
         SUM("delta") AS "delta",
         SUM("delta") / NULLIF(MAX("dimension_gross"), 0) AS "contribution",
         MAX("dimension_delta") AS "dimension_delta",
         MAX("dimension_gross") AS "dimension_gross",
         MAX("__period_count") AS "__period_count"
  FROM scored
  WHERE "__rank" > {step.top_k}
  GROUP BY "dimension"
)
SELECT "dimension", "member", "current_value", "previous_value", "delta", "contribution",
       "dimension_delta", "dimension_gross", "__period_count" AS "period_count"
FROM final
ORDER BY "dimension", abs("delta") DESC NULLS LAST"""

    # ------------------------------------------------------------------
    # drilldown
    # ------------------------------------------------------------------
    def _compile_drilldown(self, step: DrilldownStep, previous: str, table: TableInfo) -> str:
        source = previous
        if step.filters:
            conditions = []
            for condition in step.filters:
                column = self._column(condition.column, table)
                conditions.append(
                    filter_condition_sql(
                        column.name, condition.op, condition.value, dtype=column.dtype
                    )
                )
            source = "base"
            base_cte = (
                "WITH base AS (\n"
                f"  SELECT * FROM {previous}\n"
                f"  WHERE {' AND '.join(conditions)}\n"
                ")\n"
            )
        else:
            base_cte = ""

        dimensions = []
        for name in step.dimensions:
            column = self._column(name, table)
            expression = quote_ident(column.name)
            if column.name != name:
                expression += f" AS {quote_ident(name)}"
            dimensions.append(expression)
        alias = drilldown_alias(step.metric, step.aggregation)
        if step.metric is None:
            aggregate = "COUNT(*)"
        else:
            metric_column = quote_ident(self._column(step.metric, table).name)
            aggregate = f"{_agg_function(step.aggregation)}({metric_column})"
        sql = (
            base_cte + "SELECT " + ", ".join([*dimensions, f"{aggregate} AS {quote_ident(alias)}"])
        )
        sql += f"\nFROM {source}"
        if dimensions:
            sql += "\nGROUP BY " + ", ".join(str(index + 1) for index in range(len(dimensions)))
        if step.top_k is not None:
            sql += f"\nORDER BY {quote_ident(alias)} DESC NULLS LAST\nLIMIT {step.top_k}"
        elif dimensions:
            sql += "\nORDER BY " + ", ".join(str(index + 1) for index in range(len(dimensions)))
        return sql

    # ------------------------------------------------------------------
    # sort / top_n / limit / export
    # ------------------------------------------------------------------
    def _compile_sort(self, step: SortStep, previous: str, schema: list[str]) -> str:
        column = step.column or schema[-1]
        direction = "ASC" if step.direction == "asc" else "DESC"
        return f"SELECT * FROM {previous}\nORDER BY {quote_ident(column)} {direction} NULLS LAST"

    def _compile_top_n(self, step: TopNStep, previous: str, schema: list[str]) -> str:
        column = step.column or schema[-1]
        direction = "ASC" if step.direction == "asc" else "DESC"
        return (
            f"SELECT * FROM {previous}\n"
            f"ORDER BY {quote_ident(column)} {direction} NULLS LAST\n"
            f"LIMIT {step.n}"
        )

    def _compile_export(self, step: ExportStep, previous: str, table: TableInfo) -> str:
        columns = [quote_ident(self._canonical(name, table)) for name in step.columns]
        limit = min(step.limit or self.settings.export_max_rows, self.settings.export_max_rows)
        sql = f"SELECT {', '.join(columns)}\nFROM {previous}"
        if step.filters:
            conditions = []
            for condition in step.filters:
                column = self._column(condition.column, table)
                conditions.append(
                    filter_condition_sql(
                        column.name, condition.op, condition.value, dtype=column.dtype
                    )
                )
            sql += "\nWHERE " + " AND ".join(conditions)
        return sql + f"\nLIMIT {limit}"

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _column(self, name: str, table: TableInfo) -> ColumnInfo:
        column, message = table.resolve_column(name)
        if column is None:
            raise PlanValidationError(str(message), details={"column": name})
        return column

    @staticmethod
    def _canonical(name: str, table: TableInfo) -> str:
        column, _ = table.resolve_column(name)
        return column.name if column is not None else str(name)


def _aggregate_sql(metric: MetricSpec, table: TableInfo) -> str:
    if metric.function == "count" and metric.column is None:
        return "COUNT(*)"
    if metric.column is None:  # pragma: no cover - 校验器已拦截
        raise PlanValidationError(f"{metric.function} 聚合必须指定指标列")
    column, message = table.resolve_column(metric.column)
    if column is None:
        raise PlanValidationError(str(message), details={"column": metric.column})
    if metric.function == "distinct":
        return f"COUNT(DISTINCT {quote_ident(column.name)})"
    return f"{_agg_function(metric.function)}({quote_ident(column.name)})"


def _aggregate_column_sql(aggregation: str, column_name: str, table: TableInfo) -> str:
    column, message = table.resolve_column(column_name)
    if column is None:
        raise PlanValidationError(str(message), details={"column": column_name})
    if aggregation == "count":
        return f"COUNT({quote_ident(column.name)})"
    return f"{_agg_function(aggregation)}({quote_ident(column.name)})"


def _agg_function(aggregation: str) -> str:
    if aggregation == "distinct":
        return "COUNT"
    if aggregation not in _AGG_FUNCTIONS:
        raise PlanValidationError(f"不支持的聚合函数：{aggregation}")
    return _AGG_FUNCTIONS[aggregation]


def _temporal_format(column: ColumnInfo) -> str | None:
    value = column.temporal.get("format")
    return str(value) if value else None


def _indent(text: str, spaces: int = 2) -> str:
    pad = " " * spaces
    return "\n".join(pad + line if line else line for line in text.splitlines())


__all__ = ["PlanCompiler"]
