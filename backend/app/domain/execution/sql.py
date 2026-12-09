"""SQL 片段工具：标识符/字面量转义、时间表达式与条件编译。

编译器只接受白名单结构（见 ``plan.py``），所有列名都来自列画像的
精确/同义词匹配，绝不把 LLM 原始文本拼进 SQL；本模块负责最后一层的
确定性转义，杜绝注入面。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.errors import PlanValidationError


def quote_ident(name: str) -> str:
    """DuckDB 标识符转义（双引号包裹，内部双引号翻倍）。"""
    return '"' + str(name).replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    """字符串字面量转义。"""
    return "'" + str(value).replace("'", "''") + "'"


def render_literal(value: Any) -> str:
    """把 Python 标量渲染为 SQL 字面量（仅标量，列表由调用方展开）。"""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int,)):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):  # NaN / Infinity
            raise PlanValidationError("筛选值不合法：不支持 NaN/Infinity")
        return repr(value)
    if isinstance(value, datetime):
        return f"TIMESTAMP {quote_literal(value.isoformat(sep=' '))}"
    if isinstance(value, date):
        return f"DATE {quote_literal(value.isoformat())}"
    return quote_literal(str(value))


def render_value_list(values: list[Any]) -> str:
    if not values:
        raise PlanValidationError("筛选条件 in 的取值列表不能为空")
    return ", ".join(render_literal(value) for value in values)


def column_expression(column: str) -> str:
    return quote_ident(column)


def temporal_expression(
    column: str, *, dtype: str, temporal_format: str | None, granularity: str
) -> str:
    """把时间列统一转换为可用于比较/分组的周期表达式。

    - 原生 datetime / timestamp：``date_trunc(granularity, col)``；
    - 已按粒度存储的字符串（``YYYY-MM`` / ``YYYY-MM-DD``）：月/日粒度直接使用；
      需要更粗粒度时用 ``substr``/``date_trunc``；
    - YYYYMMDD / YYYYMM / YYYY 数字/字符串：先解析为日期再截断；
    - Excel 序列号：按 1899-12-30 起始转换。
    """
    q = quote_ident(column)
    fmt = temporal_format or ""
    trunc = f"date_trunc('{_safe_granularity(granularity)}', "
    if dtype == "datetime":
        return trunc + f"{q})"
    if fmt == "excel_serial":
        base = f"CAST(DATE '1899-12-30' + CAST({q} AS INTEGER) AS TIMESTAMP)"
        return trunc + f"{base})"
    if fmt in {"YYYY", "YYYY年"}:
        return q
    if fmt in {"YYYY-MM", "YYYY/M", "中文年月"}:
        if granularity == "month":
            return q
        if granularity == "year":
            return f"substr(CAST({q} AS VARCHAR), 1, 4)"
        return trunc + f"try_strptime(CAST({q} AS VARCHAR), '%Y-%m'))"
    if fmt in {"YYYY-MM-DD", "YYYY/M/D", "M/D/YYYY", "中文年月日", "ISO_DATETIME", "datetime"}:
        return trunc + f"try_cast({q} AS TIMESTAMP))"
    if fmt == "YYYYMMDD":
        return trunc + f"try_strptime(CAST({q} AS VARCHAR), '%Y%m%d'))"
    if fmt == "YYYYMM":
        return trunc + f"try_strptime(CAST({q} AS VARCHAR), '%Y%m'))"
    if fmt == "YYYY-Www":
        return q
    # 未知格式：尽力尝试 ISO 解析，失败的行周期为 NULL（不会静默错数）
    return trunc + f"try_cast({q} AS TIMESTAMP))"


_ALLOWED_GRANULARITIES = {"day", "week", "month", "quarter", "year"}


def _safe_granularity(granularity: str) -> str:
    if granularity not in _ALLOWED_GRANULARITIES:
        raise PlanValidationError(f"不支持的时间粒度：{granularity}")
    return granularity


def filter_condition_sql(column: str, op: str, value: Any, *, dtype: str) -> str:
    """把单个筛选条件编译为 SQL 布尔表达式（op 已由 DSL 白名单约束）。"""
    col = quote_ident(column)
    if op == "eq":
        return f"{col} IS NULL" if value is None else f"{col} = {_literal_for_type(value, dtype)}"
    if op == "in":
        if not isinstance(value, (list, tuple)):
            raise PlanValidationError("筛选条件 in 的 value 必须是数组")
        values = list(value)
        if any(item is None for item in values):
            # NULL 不参与 IN 比较；显式处理为 OR IS NULL
            non_null = [item for item in values if item is not None]
            parts = [f"{col} IN ({render_value_list(non_null)})"] if non_null else []
            parts.append(f"{col} IS NULL")
            return "(" + " OR ".join(parts) + ")"
        return f"{col} IN ({render_value_list(values)})"
    if op == "between":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise PlanValidationError("筛选条件 between 的 value 必须是两个元素的数组")
        low, high = value
        return f"{col} BETWEEN {_literal_for_type(low, dtype)} AND {_literal_for_type(high, dtype)}"
    if op == "gt":
        return f"{col} > {_literal_for_type(value, dtype)}"
    if op == "lt":
        return f"{col} < {_literal_for_type(value, dtype)}"
    raise PlanValidationError(f"不支持的筛选操作符：{op}")


def _literal_for_type(value: Any, dtype: str) -> str:
    """按列类型做一次轻量转换后渲染字面量，避免字符串/数字比较的隐式歧义。"""
    if value is None:
        return "NULL"
    if dtype in {"int", "float"} and isinstance(value, str):
        text = value.strip()
        try:
            return str(int(text)) if dtype == "int" else repr(float(text))
        except ValueError as exc:
            raise PlanValidationError(f"筛选值「{value}」不是合法数字") from exc
    if dtype == "bool" and isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "是"}:
            return "TRUE"
        if lowered in {"false", "0", "否"}:
            return "FALSE"
        raise PlanValidationError(f"筛选值「{value}」不是合法布尔值")
    return render_literal(value)


__all__ = [
    "column_expression",
    "filter_condition_sql",
    "quote_ident",
    "quote_literal",
    "render_literal",
    "render_value_list",
    "temporal_expression",
]
