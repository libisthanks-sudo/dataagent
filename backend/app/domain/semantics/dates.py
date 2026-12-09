"""时间格式识别与粒度推断。

覆盖架构文档 2.5 要求的时间列补充信息：日期格式推断（``2026-11``、
``2026/11/1``、``20261101``、Excel 序列号）、粒度（日/周/月/年）。
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

Granularity = Literal["day", "week", "month", "year"]

# 判定日期字符串时要求至少 95% 的样本符合单一格式。
MATCH_THRESHOLD = 0.95

EXCEL_EPOCH = datetime(1899, 12, 30)


@dataclass(frozen=True, slots=True)
class DatePattern:
    """一种可识别的日期格式。"""

    key: str
    regex: re.Pattern[str]
    strptime: str | None
    granularity: Granularity
    require_header_hint: bool = False
    example: str = ""


def _p(
    key: str,
    pattern: str,
    strptime: str | None,
    granularity: Granularity,
    *,
    require_header_hint: bool = False,
    example: str = "",
) -> DatePattern:
    return DatePattern(
        key=key,
        regex=re.compile(pattern),
        strptime=strptime,
        granularity=granularity,
        require_header_hint=require_header_hint,
        example=example,
    )


# 顺序即优先级（更具体的格式在前）。
DATE_PATTERNS: tuple[DatePattern, ...] = (
    _p(
        "ISO_DATETIME",
        r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?(\.\d+)?$",
        "%Y-%m-%dT%H:%M:%S",
        "day",
        example="2026-11-01 08:30:00",
    ),
    _p("YYYY-MM-DD", r"^\d{4}-\d{2}-\d{2}$", "%Y-%m-%d", "day", example="2026-11-01"),
    _p("YYYY/M/D", r"^\d{4}/\d{1,2}/\d{1,2}$", "%Y/%m/%d", "day", example="2026/11/1"),
    _p(
        "中文年月日", r"^\d{4}年\d{1,2}月\d{1,2}日$", "%Y年%m月%d日", "day", example="2026年11月1日"
    ),
    _p("M/D/YYYY", r"^\d{1,2}/\d{1,2}/\d{4}$", "%m/%d/%Y", "day", example="11/1/2026"),
    _p("YYYY-MM", r"^\d{4}-\d{1,2}$", "%Y-%m", "month", example="2026-11"),
    _p("YYYY/M", r"^\d{4}/\d{1,2}$", "%Y/%m", "month", example="2026/11"),
    _p("中文年月", r"^\d{4}年\d{1,2}月$", "%Y年%m月", "month", example="2026年11月"),
    _p("YYYY-Www", r"^\d{4}-W\d{1,2}$", None, "week", example="2026-W45"),
    _p(
        "YYYYMMDD",
        r"^\d{8}$",
        "%Y%m%d",
        "day",
        require_header_hint=True,
        example="20261101",
    ),
    _p(
        "YYYYMM",
        r"^\d{6}$",
        "%Y%m",
        "month",
        require_header_hint=True,
        example="202611",
    ),
    _p("YYYY年", r"^\d{4}年$", "%Y年", "year", require_header_hint=True, example="2026年"),
    _p(
        "YYYY",
        r"^\d{4}$",
        "%Y",
        "year",
        require_header_hint=True,
        example="2026",
    ),
)

_TEMPORAL_HINT_WORDS = (
    "日期",
    "时间",
    "月份",
    "年月",
    "周期",
    "date",
    "time",
    "month",
    "period",
    "week",
    "year",
)
_TEMPORAL_HINT_EXCLUDES = ("年龄", "年薪", "年假", "年限", "年份分", "周龄")


def header_is_temporal(column_name: str) -> bool:
    """列名是否带有时间语义提示（用于 Excel 序列号 / 纯数字日期消歧）。"""
    name = (column_name or "").strip().lower()
    if any(word in name for word in _TEMPORAL_HINT_EXCLUDES):
        return False
    if any(word in name for word in _TEMPORAL_HINT_WORDS):
        return True
    # 单独一个「年」「周」：需作为词尾或整列名出现，避免「年薪」「周年」误伤
    return name in {"年", "周", "月", "日"} or name.endswith(("年份", "年度", "年月"))


def try_parse_pattern(value: str, pattern: DatePattern) -> datetime | None:
    """按指定格式解析，失败返回 None（不做静默猜测）。"""
    if pattern.key == "ISO_DATETIME":
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    if pattern.strptime is None:
        # ISO 周格式在 Python 中没有等价 strptime 模板，用正则 + 周校验
        if pattern.key == "YYYY-Www":
            match = re.match(r"^(\d{4})-W(\d{1,2})$", value)
            if not match:
                return None
            year, week = int(match.group(1)), int(match.group(2))
            if not 1 <= week <= 53:
                return None
            try:
                return datetime.fromisocalendar(year, week, 1)
            except ValueError:
                return None
        return None
    try:
        return datetime.strptime(value, pattern.strptime)
    except ValueError:
        return None


def detect_date_format(
    values: list[Any],
    *,
    column_name: str = "",
    threshold: float = MATCH_THRESHOLD,
) -> DatePattern | None:
    """从字符串样本中识别单一日期格式。

    仅当某格式覆盖至少 ``threshold`` 的非空样本时才认定，
    避免把编号类字符串误判为日期。
    """
    strings = [v.strip() for v in values if isinstance(v, str) and v.strip()]
    if not strings:
        return None
    if len(strings) > 1000:
        strings = strings[:1000]
    header_hint = header_is_temporal(column_name)

    for pattern in DATE_PATTERNS:
        if pattern.require_header_hint and not header_hint:
            continue
        matched = 0
        for value in strings:
            if not pattern.regex.match(value):
                continue
            if try_parse_pattern(value, pattern) is None:
                continue
            matched += 1
        if matched / len(strings) >= threshold:
            return pattern
    return None


def excel_serial_to_datetime(value: float) -> datetime | None:
    """Excel 日期序列号（1900 日期系统）转 datetime；非法范围返回 None。"""
    try:
        serial = float(value)
    except (TypeError, ValueError):
        return None
    if not 1 <= serial <= 2_958_465:  # 1900-01-01 ~ 9999-12-31
        return None
    return EXCEL_EPOCH + timedelta(days=serial)


def looks_like_excel_serial(values: list[Any]) -> bool:
    """整数序列号是否落在常见 Excel 日期区间（1954 ~ 2119）。"""
    numbers = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if isinstance(value, float) and not value.is_integer():
            return False
        numbers.append(int(value))
    return bool(numbers) and all(20000 <= n <= 80000 for n in numbers)


def looks_like_year_numbers(values: list[Any]) -> bool:
    numbers = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        numbers.append(value)
    return bool(numbers) and all(1900 <= n <= 2100 for n in numbers)


def looks_like_yyyymmdd_numbers(values: list[Any]) -> bool:
    """8 位整数是否全部是合法 ``YYYYMMDD``。"""
    numbers = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        if not (19000101 <= value <= 29991231):
            return False
        numbers.append(value)
    if not numbers:
        return False
    for value in numbers:
        try:
            datetime.strptime(str(value), "%Y%m%d")
        except ValueError:
            return False
    return True


def derive_granularity(
    values: list[datetime],
    base: Granularity = "day",
) -> Granularity:
    """根据实际时间点推断粒度。

    - 全部为每月 1 号 → month
    - 全部为每年 1 月 1 号 → year
    - 相邻日期差均为 7 天 → week
    - 其余沿用格式粒度
    """
    if base in {"week", "month", "year"}:
        return base
    dates = sorted({value.date() for value in values})
    if len(dates) >= 2:
        if all(d.month == 1 and d.day == 1 for d in dates) and len({d.year for d in dates}) == len(
            dates
        ):
            return "year"
        if all(d.day == 1 for d in dates) and len({(d.year, d.month) for d in dates}) == len(dates):
            return "month"
        diffs = [(b - a).days for a, b in itertools.pairwise(dates)]
        if diffs and all(diff > 0 and diff % 7 == 0 for diff in diffs) and max(diffs) == 7:
            return "week"
    return "day"


def truncate_period(value: datetime, granularity: Granularity) -> date:
    """把时间点归一到周期（用于计算周期数）。"""
    if granularity == "year":
        return date(value.year, 1, 1)
    if granularity == "month":
        return date(value.year, value.month, 1)
    if granularity == "week":
        return value.date() - timedelta(days=value.weekday())
    return value.date()


__all__ = [
    "DATE_PATTERNS",
    "DatePattern",
    "Granularity",
    "derive_granularity",
    "detect_date_format",
    "excel_serial_to_datetime",
    "header_is_temporal",
    "looks_like_excel_serial",
    "looks_like_year_numbers",
    "looks_like_yyyymmdd_numbers",
    "truncate_period",
    "try_parse_pattern",
]
