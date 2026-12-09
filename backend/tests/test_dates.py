"""日期格式识别与粒度推断测试。"""

from __future__ import annotations

from datetime import datetime

from app.domain.semantics.dates import (
    DATE_PATTERNS,
    derive_granularity,
    detect_date_format,
    excel_serial_to_datetime,
    header_is_temporal,
    looks_like_excel_serial,
    looks_like_year_numbers,
    looks_like_yyyymmdd_numbers,
    truncate_period,
)


def _keys() -> set[str]:
    return {pattern.key for pattern in DATE_PATTERNS}


def test_pattern_keys_cover_documented_formats() -> None:
    keys = _keys()
    assert {"YYYY-MM", "YYYY/M/D", "YYYYMMDD", "excel_serial"}.issubset(keys | {"excel_serial"})


def test_detect_month_format() -> None:
    pattern = detect_date_format(["2026-01", "2026-02", "2026-03"], column_name="月份")
    assert pattern is not None and pattern.key == "YYYY-MM"
    assert pattern.granularity == "month"


def test_detect_day_formats() -> None:
    assert detect_date_format(["2026/11/1", "2026/11/2"]).key == "YYYY/M/D"  # type: ignore[union-attr]
    assert detect_date_format(["2026-11-01", "2026-11-02"]).key == "YYYY-MM-DD"  # type: ignore[union-attr]
    assert detect_date_format(["2026年11月1日", "2026年11月2日"]).key == "中文年月日"  # type: ignore[union-attr]


def test_detect_datetime_format() -> None:
    pattern = detect_date_format(["2026-11-01T08:00:00", "2026-11-01 09:30:00"])
    assert pattern is not None and pattern.key == "ISO_DATETIME"


def test_yyyymmdd_requires_header_hint() -> None:
    values = ["20260101", "20260102", "20260103"]
    assert detect_date_format(values, column_name="订单编码") is None
    pattern = detect_date_format(values, column_name="日期")
    assert pattern is not None and pattern.key == "YYYYMMDD"


def test_noise_rejected() -> None:
    assert detect_date_format(["2026-01", "abc", "123", "2026-02"]) is None


def test_header_is_temporal() -> None:
    assert header_is_temporal("月份")
    assert header_is_temporal("order_date")
    assert header_is_temporal("年份")
    assert not header_is_temporal("年龄")
    assert not header_is_temporal("收入")


def test_excel_serial_conversion() -> None:
    assert excel_serial_to_datetime(45000) == datetime(2023, 3, 15)
    assert excel_serial_to_datetime(-1) is None
    assert looks_like_excel_serial([45000, 45001])
    assert not looks_like_excel_serial([10, 20])


def test_numeric_date_helpers() -> None:
    assert looks_like_year_numbers([2024, 2025])
    assert not looks_like_year_numbers([2024, 1800])
    assert looks_like_yyyymmdd_numbers([20260101, 20260102])
    assert not looks_like_yyyymmdd_numbers([20261301])


def test_granularity_inference() -> None:
    assert derive_granularity([datetime(2026, 1, 1), datetime(2026, 2, 1)]) == "month"
    assert derive_granularity([datetime(2026, 1, 1), datetime(2027, 1, 1)]) == "year"
    assert (
        derive_granularity([datetime(2026, 1, 1), datetime(2026, 1, 8), datetime(2026, 1, 15)])
        == "week"
    )
    assert derive_granularity([datetime(2026, 1, 1), datetime(2026, 1, 2)]) == "day"


def test_truncate_period() -> None:
    value = datetime(2026, 11, 18)
    assert truncate_period(value, "month").isoformat() == "2026-11-01"
    assert truncate_period(value, "year").isoformat() == "2026-01-01"
    assert truncate_period(value, "week").isoformat() == "2026-11-16"
    assert truncate_period(value, "day").isoformat() == "2026-11-18"
