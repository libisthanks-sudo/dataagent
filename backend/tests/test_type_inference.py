"""列类型推断与值转换测试。"""

from __future__ import annotations

from datetime import date, datetime

from app.domain.ingestion.type_inference import (
    InferredColumn,
    coerce_column_to_arrow,
    coerce_value,
    infer_column,
    is_empty,
    parse_number_text,
)


def test_is_empty() -> None:
    assert is_empty(None)
    assert is_empty("   ")
    assert not is_empty(0)
    assert not is_empty(False)


def test_parse_number_text() -> None:
    assert parse_number_text("1,234.5") == 1234.5
    assert parse_number_text("¥ 1,000") == 1000
    assert parse_number_text("12.5%") is None
    assert parse_number_text("abc") is None


def test_infer_integral_floats_as_int() -> None:
    column = infer_column("订单数", [1.0, 2.0, 3.0])
    assert column.kind == "int"


def test_infer_native_types() -> None:
    assert infer_column("收入", [1, 2.5]).kind == "float"
    assert infer_column("是否", [True, False]).kind == "bool"
    assert infer_column("日期", [date(2026, 1, 1)]).kind == "datetime"
    assert infer_column("备注", ["a", "b"]).kind == "string"


def test_infer_numeric_string_column() -> None:
    column = infer_column("收入", ["1,000", "2,000", "3,000"])
    assert column.kind == "int"
    value, ok = coerce_value("2,000", column)
    assert ok and value == 2000


def test_infer_month_strings_as_temporal_strings() -> None:
    column = infer_column("月份", ["2026-01", "2026-02", "2026-03"])
    assert column.kind == "string"
    assert column.temporal_format == "YYYY-MM"


def test_infer_yyyymmdd_only_with_temporal_header() -> None:
    assert infer_column("日期", [20260101, 20260102]).temporal_format == "YYYYMMDD"
    assert infer_column("订单号", [20260101, 20260102]).temporal_format is None


def test_infer_excel_serial() -> None:
    column = infer_column("日期", [45000, 45001])
    assert column.kind == "int"
    assert column.temporal_format == "excel_serial"


def test_infer_year_column() -> None:
    column = infer_column("年份", [2024, 2025, 2026])
    assert column.temporal_format == "YYYY"


def test_coercion_failures_are_reported() -> None:
    column = infer_column("收入", [1, 2])
    value, ok = coerce_value("坏值", column)
    assert value is None and ok is False
    value, ok = coerce_value("3", column)
    assert ok and value == 3


def test_coerce_datetime_from_string() -> None:
    column = infer_column("月份", ["2026-01", "2026-02"])
    # 字符串日期保留字符串类型，不做隐式转换
    value, ok = coerce_value("2026-03", column)
    assert ok and value == "2026-03"


def test_coerce_native_datetime_mixed_strings() -> None:
    column = infer_column("日期", [datetime(2026, 1, 1), "2026-01-02", "2026-01-03"])
    assert column.kind == "datetime"
    value, ok = coerce_value("2026-01-02", column)
    assert ok and value == datetime(2026, 1, 2)


def test_string_empty_cells_are_normalized_to_null() -> None:
    """空字符串/纯空白与 None 等价：否则 null_count 与枚举画像会把「空」当真实值。"""
    column = InferredColumn(name="区域", kind="string")
    array, failed, attempted, examples = coerce_column_to_arrow(
        column, ["华东", "", "   ", None, "华南"]
    )
    assert array.to_pylist() == ["华东", None, None, None, "华南"]
    assert failed == 0 and attempted == 0 and examples == []
