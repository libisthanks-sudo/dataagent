"""表头识别。

支持：跳过标题行、多级表头提示、无表头数字矩阵兜底。
识别结果用于生成列名，并把被跳过的行/警告写入解析报告。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from app.domain.ingestion.type_inference import is_empty

_MAX_COLUMN_NAME_LENGTH = 100
_ILLEGAL_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(slots=True)
class HeaderDecision:
    header_index: int | None  # 在扫描行中的下标；None 表示无表头
    columns: list[str]
    skipped_rows: int = 0
    warnings: list[str] = field(default_factory=list)


def _is_string_cell(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _is_numeric_or_date(value: Any) -> bool:
    return isinstance(value, (int, float, date, datetime)) and not isinstance(value, bool)


def _row_width(rows: list[list[Any]]) -> int:
    return max((len(row) for row in rows), default=0)


def detect_header(rows: list[list[Any]], *, scan_limit: int = 20) -> HeaderDecision:
    """从已收集的前若干非空行中识别表头。

    :param rows: 非空数据行（已去除全空行），至少包含表头候选行
    """
    if not rows:
        return HeaderDecision(header_index=None, columns=[])

    window = rows[:scan_limit]
    width = _row_width(window)
    warnings: list[str] = []

    first = window[0]
    second = window[1] if len(window) > 1 else []

    first_non_empty = sum(1 for value in first if not is_empty(value))
    second_non_empty = sum(1 for value in second if not is_empty(value))

    # 1) 标题行：第一行仅 1 个非空单元格，第二行明显更宽 → 第二行是表头
    if (
        first_non_empty <= 1
        and len(window) > 1
        and second_non_empty >= max(2, width // 2)
        and second_non_empty > first_non_empty
    ):
        warnings.append("已跳过首行标题，使用第二行作为表头")
        return _build_columns(
            window[1], header_index=1, skipped_rows=1, warnings=warnings, width=width
        )

    # 2) 无表头：首两行均为数字/日期（且首行不是年份样式的列名）
    if _headerless(first) and _headerless(second) and not _looks_like_year_header(first):
        columns = [_column_name(None, index) for index in range(width)]
        warnings.append("未检测到表头，已生成默认列名（列1…列N）")
        return HeaderDecision(header_index=None, columns=columns, skipped_rows=0, warnings=warnings)

    # 3) 多级表头提示（仅提示，MVP 只取第一行）
    if len(window) > 2:
        first_strings = sum(1 for value in first if _is_string_cell(value))
        second_strings = sum(1 for value in second if _is_string_cell(value))
        third_has_numbers = any(_is_numeric_or_date(value) for value in window[2])
        if (
            first_non_empty
            and second_non_empty
            and first_strings / max(first_non_empty, 1) >= 0.8
            and second_strings / max(second_non_empty, 1) >= 0.8
            and third_has_numbers
        ):
            warnings.append("疑似多级表头，MVP 仅取第一行作为列名")

    return _build_columns(first, header_index=0, skipped_rows=0, warnings=warnings, width=width)


def _headerless(row: list[Any]) -> bool:
    non_empty = [value for value in row if not is_empty(value)]
    if not non_empty:
        return False
    return all(_is_numeric_or_date(value) for value in non_empty)


def _looks_like_year_header(row: list[Any]) -> bool:
    values = [value for value in row if not is_empty(value)]
    return bool(values) and all(
        isinstance(value, int) and not isinstance(value, bool) and 1900 <= value <= 2100
        for value in values
    )


def _build_columns(
    header_row: list[Any],
    *,
    header_index: int,
    skipped_rows: int,
    warnings: list[str],
    width: int,
) -> HeaderDecision:
    columns: list[str] = []
    seen: dict[str, int] = {}
    for index in range(width):
        raw = header_row[index] if index < len(header_row) else None
        name = _column_name(raw, index)
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        columns.append(name)
    return HeaderDecision(
        header_index=header_index,
        columns=columns,
        skipped_rows=skipped_rows,
        warnings=warnings,
    )


def _column_name(raw: Any, index: int) -> str:
    if is_empty(raw):
        return f"列{index + 1}"
    text = raw.isoformat() if isinstance(raw, (date, datetime)) else str(raw)
    text = _ILLEGAL_CONTROL.sub(" ", text).strip()
    text = re.sub(r"\s+", " ", text)
    return text[:_MAX_COLUMN_NAME_LENGTH] or f"列{index + 1}"


__all__ = ["HeaderDecision", "detect_header"]
