"""表格列类型推断与值强制转换（xlsx 解析路径）。

原则：类型推断只基于样本；全量写入时若强制转换失败率超过阈值则明确报错，
低于阈值则把脏值记入解析报告（不静默错数）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import pyarrow as pa

from app.domain.interfaces import DType
from app.domain.semantics.dates import (
    DATE_PATTERNS,
    DatePattern,
    detect_date_format,
    try_parse_pattern,
)
from app.domain.semantics.inference import temporal_format_from_numbers

KIND_TO_DUCKDB: dict[DType, str] = {
    "int": "BIGINT",
    "float": "DOUBLE",
    "string": "VARCHAR",
    "datetime": "TIMESTAMP",
    "bool": "BOOLEAN",
}

KIND_TO_ARROW: dict[DType, pa.DataType] = {
    "int": pa.int64(),
    "float": pa.float64(),
    "string": pa.string(),
    "datetime": pa.timestamp("us"),
    "bool": pa.bool_(),
}

_NUMBER_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_CURRENCY_CHARS = "¥$€£"
_THOUSANDS_SEPARATORS = (",", "，", "_", " ")
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_ARROW_ERRORS = (pa.ArrowInvalid, pa.ArrowTypeError, TypeError, ValueError, OverflowError)


@dataclass(frozen=True, slots=True)
class InferredColumn:
    name: str
    kind: DType
    temporal_format: str | None = None

    @property
    def date_pattern(self) -> DatePattern | None:
        return pattern_by_key(self.temporal_format)


def pattern_by_key(key: str | None) -> DatePattern | None:
    if not key:
        return None
    for pattern in DATE_PATTERNS:
        if pattern.key == key:
            return pattern
    return None


def is_empty(value: Any) -> bool:
    if value is None:
        return True
    return isinstance(value, str) and not value.strip()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_number_text(text: str) -> float | None:
    """解析「1,234」「¥ 1,234.5」类文本为数字；不做隐式百分比换算。"""
    cleaned = text.strip()
    for separator in _THOUSANDS_SEPARATORS:
        cleaned = cleaned.replace(separator, "")
    cleaned = cleaned.strip(_CURRENCY_CHARS).strip()
    if not _NUMBER_PATTERN.match(cleaned):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _string_numeric_ratio(values: list[Any]) -> tuple[float, bool]:
    """返回（可解析为数字的比例，是否全部为整数形式）。"""
    parseable = 0
    all_integral = True
    checked = 0
    for value in values:
        if not isinstance(value, str):
            continue
        checked += 1
        number = parse_number_text(value)
        if number is None:
            continue
        parseable += 1
        if not float(number).is_integer() or "." in value:
            all_integral = False
    if checked == 0:
        return 0.0, False
    return parseable / checked, all_integral


def infer_column(name: str, values: list[Any]) -> InferredColumn:
    """基于样本值推断列类型（native 值优先，字符串做格式识别）。"""
    non_null = [value for value in values if not is_empty(value)]
    if not non_null:
        return InferredColumn(name=name, kind="string")

    bools = sum(1 for value in non_null if isinstance(value, bool))
    numbers = [value for value in non_null if _is_number(value)]
    datetimes = [value for value in non_null if isinstance(value, (datetime, date))]
    strings = [value for value in non_null if isinstance(value, str)]
    total = len(non_null)

    # 纯布尔
    if bools == total:
        return InferredColumn(name=name, kind="bool")

    # 纯数值（含布尔混入时按数值处理：True→1）
    if numbers and (len(numbers) + bools) == total:
        all_int = _all_integral(numbers)
        kind: DType = "int" if all_int else "float"
        temporal = temporal_format_from_numbers(name, _numeric_values(non_null), is_integer=all_int)
        return InferredColumn(name=name, kind=kind, temporal_format=temporal)

    # 纯日期时间
    if datetimes and len(datetimes) == total:
        return InferredColumn(name=name, kind="datetime", temporal_format="datetime")

    # 纯字符串：日期格式 → 数字文本 → 文本
    if len(strings) == total:
        date_pattern = detect_date_format(strings, column_name=name)
        if date_pattern is not None:
            return InferredColumn(name=name, kind="string", temporal_format=date_pattern.key)
        ratio, all_integral = _string_numeric_ratio(non_null)
        if ratio >= 0.95:
            kind = "int" if all_integral else "float"
            temporal = temporal_format_from_numbers(
                name, _numeric_values(non_null), is_integer=kind == "int"
            )
            return InferredColumn(name=name, kind=kind, temporal_format=temporal)
        return InferredColumn(name=name, kind="string")

    # 混合：数字 + 数字文本
    if numbers or bools:
        ratio, all_integral = _string_numeric_ratio(non_null)
        numeric_share = (len(numbers) + bools) / total
        combined = numeric_share + ratio * (len(strings) / total)
        if combined >= 0.95:
            all_int = all_integral and _all_integral(numbers)
            kind = "int" if all_int else "float"
            temporal = temporal_format_from_numbers(
                name, _numeric_values(non_null), is_integer=kind == "int"
            )
            return InferredColumn(name=name, kind=kind, temporal_format=temporal)

    # 混合：日期原生 + 日期文本
    if datetimes:
        string_dates = detect_date_format(strings, column_name=name) if strings else None
        if string_dates is not None and len(datetimes) + len(strings) == total:
            return InferredColumn(name=name, kind="datetime", temporal_format=string_dates.key)
        if len(datetimes) / total >= 0.95:
            return InferredColumn(name=name, kind="datetime", temporal_format="datetime")

    return InferredColumn(name=name, kind="string")


def _all_integral(values: list[Any]) -> bool:
    """数值样本是否全为整数（Excel/calamine 可能把整数存为 float）。"""
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            continue
        if isinstance(value, float) and value.is_integer():
            continue
        return False
    return True


def _numeric_values(values: list[Any]) -> list[float | int]:
    parsed: list[float | int] = []
    for value in values:
        if isinstance(value, bool):
            parsed.append(int(value))
        elif _is_number(value):
            parsed.append(value)
        elif isinstance(value, str):
            number = parse_number_text(value)
            if number is not None:
                parsed.append(number)
    return parsed


def coerce_value(value: Any, column: InferredColumn) -> tuple[Any, bool]:
    """把原始单元格值转换为目标类型。

    返回 ``(转换后的值, 是否成功)``；空值返回 ``(None, True)``；
    失败返回 ``(None, False)``，由调用方统计并决定是否中止。
    """
    if is_empty(value):
        return None, True
    if isinstance(value, float) and math.isnan(value):
        return None, True

    kind = column.kind
    if kind == "string":
        return _to_string(value), True
    if kind == "bool":
        if isinstance(value, bool):
            return value, True
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "yes", "是", "1"}:
                return True, True
            if normalized in {"false", "no", "否", "0"}:
                return False, True
        return None, False
    if kind == "int":
        if isinstance(value, bool):
            return int(value), True
        if isinstance(value, int):
            return (value, True) if _INT64_MIN <= value <= _INT64_MAX else (None, False)
        if isinstance(value, float):
            if math.isfinite(value) and value.is_integer():
                return (int(value), True) if _INT64_MIN <= value <= _INT64_MAX else (None, False)
            return None, False
        if isinstance(value, str):
            number = parse_number_text(value)
            if number is not None and math.isfinite(number) and float(number).is_integer():
                return int(number), True
        return None, False
    if kind == "float":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value), True
        if isinstance(value, bool):
            return float(int(value)), True
        if isinstance(value, str):
            number = parse_number_text(value)
            if number is not None:
                return number, True
        return None, False
    if kind == "datetime":
        if isinstance(value, datetime):
            return value, True
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day), True
        if isinstance(value, str):
            pattern = column.date_pattern
            if pattern is not None:
                parsed = try_parse_pattern(value.strip(), pattern)
                if parsed is not None:
                    return parsed, True
            try:
                return datetime.fromisoformat(value.strip()), True
            except ValueError:
                return None, False
        return None, False
    return None, False


def _to_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def build_arrow_table(columns: list[InferredColumn], rows: list[list[Any]]) -> pa.Table:
    """按显式 schema 构建 Arrow 批次（None 安全；测试/小数据路径使用）。"""
    values_by_column = list(zip(*rows, strict=False))
    arrays = [
        coerce_column_to_arrow(column, list(values_by_column[index]))[0]
        for index, column in enumerate(columns)
    ]
    return pa.Table.from_arrays(arrays, names=[column.name for column in columns])


def coerce_column_to_arrow(
    column: InferredColumn, values: Sequence[Any]
) -> tuple[pa.Array, int, int, list[str]]:
    """整列批量转换，返回 ``(arrow 数组, 失败数, 尝试数, 失败示例)``。

    常见情形（整列原生类型一致）走 pyarrow 的 C++ 批量转换，
    避免逐单元格的 Python 开销；脏列回退到逐值转换并精确计数。
    """
    try:
        array = _bulk_arrow_array(column, values)
        return array, 0, 0, []
    except _ARROW_ERRORS:
        return _coerce_slow(column, values)


def coerce_arrow_column(
    column: InferredColumn, array: pa.Array
) -> tuple[pa.Array, int, int, list[str]]:
    """列式读取路径的类型规整：直接复用 Arrow 数据或做整列安全转换。

    只有当源 Arrow 类型与推断类型族一致、或存在无损的整列转换时才走
    向量化快路径；字符串里的脏值（如「1,234」「不是数字」）会让整列
    cast 失败，此时回退到逐值转换并按旧口径精确统计失败。
    """
    kind = column.kind
    target = KIND_TO_ARROW[kind]
    if pa.types.is_null(array.type):
        return pa.nulls(len(array), target), 0, 0, []
    if _arrow_kind_matches(kind, array.type):
        try:
            return _cast_arrow(array, target), 0, 0, []
        except _ARROW_ERRORS:
            pass
    elif _arrow_cast_allowed(kind, array.type):
        try:
            converted = _cast_arrow(array, target)
            if kind == "float" and _has_non_finite(converted):
                raise pa.ArrowInvalid("包含非有限数值")
            return converted, 0, 0, []
        except _ARROW_ERRORS:
            pass
    return coerce_column_to_arrow(column, array.to_pylist())


def _arrow_kind_matches(kind: DType, arrow_type: pa.DataType) -> bool:
    if kind == "string":
        return pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type)
    if kind == "int":
        return pa.types.is_integer(arrow_type)
    if kind == "float":
        return pa.types.is_floating(arrow_type)
    if kind == "bool":
        return pa.types.is_boolean(arrow_type)
    if kind == "datetime":
        return pa.types.is_timestamp(arrow_type) or pa.types.is_date(arrow_type)
    return False


def _arrow_cast_allowed(kind: DType, arrow_type: pa.DataType) -> bool:
    if pa.types.is_null(arrow_type):
        return True
    if kind in {"int", "float"}:
        return (
            pa.types.is_integer(arrow_type)
            or pa.types.is_floating(arrow_type)
            or pa.types.is_string(arrow_type)
            or pa.types.is_large_string(arrow_type)
        )
    if kind == "datetime":
        return pa.types.is_timestamp(arrow_type) or pa.types.is_date(arrow_type)
    return False


def _cast_arrow(array: pa.Array, target: pa.DataType) -> pa.Array:
    if array.type == target:
        return array
    return array.cast(target, safe=True)


def _has_non_finite(array: pa.Array) -> bool:
    import pyarrow.compute as pc

    return bool(pc.any(pc.is_nan(array)).as_py() or pc.any(pc.is_inf(array)).as_py())


def _bulk_arrow_array(column: InferredColumn, values: Sequence[Any]) -> pa.Array:
    kind = column.kind
    non_null = [value for value in values if value is not None]

    if kind == "int":
        if all(type(value) is int for value in non_null):
            return pa.array(values, type=pa.int64())
        if all(type(value) is int or type(value) is float for value in non_null):
            # 先整列转 float64，再由 Arrow 安全转换（非整值会抛错 → 回退逐值）
            return pa.array(values, type=pa.float64()).cast(pa.int64(), safe=True)
        raise pa.ArrowTypeError("int 列包含非数值单元格")

    if kind == "float":
        if all(type(value) is int or type(value) is float for value in non_null):
            return pa.array(values, type=pa.float64())
        raise pa.ArrowTypeError("float 列包含非数值单元格")

    if kind == "string":
        # 空字符串/纯空白单元格在语义上等于空值（与慢路径 coerce_value 一致），
        # 否则 null_count / 空值率 / 枚举值会把「空」当成一个真实取值。
        normalized = [None if is_empty(value) else value for value in values]
        non_null = [value for value in normalized if value is not None]
        if all(type(value) is str for value in non_null):
            return pa.array(normalized, type=pa.string())
        raise pa.ArrowTypeError("string 列包含非字符串单元格")

    if kind == "bool":
        if all(type(value) is bool for value in non_null):
            return pa.array(values, type=pa.bool_())
        raise pa.ArrowTypeError("bool 列包含非布尔单元格")

    if kind == "datetime":
        types = {type(value) for value in non_null}
        if not types:
            return pa.array(values, type=pa.timestamp("us"))
        if types <= {datetime}:
            return pa.array(values, type=pa.timestamp("us"))
        if types <= {date}:
            return pa.array(values, type=pa.date32())
        if types <= {date, datetime}:
            converted = [
                value
                if isinstance(value, datetime)
                else datetime(value.year, value.month, value.day)
                for value in values
            ]
            return pa.array(converted, type=pa.timestamp("us"))
        raise pa.ArrowTypeError("datetime 列包含非日期单元格")

    raise pa.ArrowTypeError(f"未知列类型：{kind}")


def _coerce_slow(
    column: InferredColumn, values: Sequence[Any]
) -> tuple[pa.Array, int, int, list[str]]:
    converted: list[Any] = []
    failures = 0
    attempted = 0
    example: str | None = None
    for value in values:
        if value is None or (type(value) is str and not value.strip()):
            converted.append(None)
            continue
        attempted += 1
        result, ok = coerce_value(value, column)
        if ok:
            converted.append(result)
        else:
            failures += 1
            converted.append(None)
            if example is None:
                example = str(value)[:60]
    array = pa.array(converted, type=KIND_TO_ARROW[column.kind])
    return array, failures, attempted, [example] if example else []


__all__ = [
    "KIND_TO_ARROW",
    "KIND_TO_DUCKDB",
    "InferredColumn",
    "build_arrow_table",
    "coerce_arrow_column",
    "coerce_column_to_arrow",
    "coerce_value",
    "infer_column",
    "is_empty",
    "parse_number_text",
    "pattern_by_key",
]
