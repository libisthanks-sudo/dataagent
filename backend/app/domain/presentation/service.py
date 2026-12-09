"""Presentation 呈现层：结果 → ECharts 图表 spec / 表格 / xlsx。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl import Workbook

from app.domain.interfaces import ExecutionStepResult, PresentationService

_MAX_CHART_POINTS = 50


class PresentationServiceImpl(PresentationService):
    def to_chart_spec(self, step_result: ExecutionStepResult) -> dict[str, Any]:
        """把已规整的步骤结果转成 ECharts option。

        规则（确定性）：
        - 时间/类别列作为 X 轴，数值列作为系列；
        - 无类别列时用行号；
        - 单类别 + 单数值且行数 ≤ 12 时前端可切换饼图（type 提示仍为 bar）。
        """
        columns = list(step_result.columns) or (
            list(step_result.rows[0].keys()) if step_result.rows else []
        )
        rows = step_result.rows[:_MAX_CHART_POINTS]
        if not rows or not columns:
            return {
                "type": "bar",
                "option": {"xAxis": {"type": "category", "data": []}, "series": []},
            }

        numeric_columns = [column for column in columns if _is_numeric_column(rows, column)]
        category_columns = [column for column in columns if column not in numeric_columns]
        if not numeric_columns:
            return {"type": "table", "option": {}}

        category = category_columns[0] if category_columns else None
        categories = (
            [str(row.get(category, "")) for row in rows]
            if category
            else [str(index + 1) for index in range(len(rows))]
        )

        series: list[dict[str, Any]] = []
        for column in numeric_columns[:6]:
            series.append(
                {
                    "name": column,
                    "type": "bar",
                    "data": [_as_number(row.get(column)) for row in rows],
                    "emphasis": {"focus": "series"},
                }
            )

        # 周期序列（compare / anomaly）用折线更直观
        chart_type = "line" if category and _looks_temporal(category, categories) else "bar"
        for item in series:
            item["type"] = chart_type

        option: dict[str, Any] = {
            "tooltip": {"trigger": "axis"},
            "legend": {"top": 0},
            "grid": {"left": 12, "right": 16, "top": 36, "bottom": 8, "containLabel": True},
            "xAxis": {"type": "category", "data": categories, "axisLabel": {"interval": 0}},
            "yAxis": {"type": "value"},
            "series": series,
        }
        return {"type": chart_type, "option": option}

    def export_xlsx(self, step_result: ExecutionStepResult, target: Path) -> Path:
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "分析结果"
        columns = step_result.columns or (list(step_result.rows[0]) if step_result.rows else [])
        worksheet.append(columns)
        for row in step_result.rows:
            worksheet.append([row.get(column) for column in columns])
        workbook.save(target)
        return target


def _is_numeric_column(rows: list[dict[str, Any]], column: str) -> bool:
    values = [row.get(column) for row in rows if row.get(column) is not None]
    return bool(values) and all(
        isinstance(value, (int, float)) and not isinstance(value, bool) for value in values
    )


def _as_number(value: Any) -> float | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _looks_temporal(column: str, values: list[str]) -> bool:
    if any(key in column for key in ("周期", "时间", "日期", "月", "年", "period", "date", "time")):
        return True
    return bool(values) and all(_is_period_like(value) for value in values[:8])


def _is_period_like(value: str) -> bool:
    text = value.strip()
    parts = text.replace("/", "-").split("-")
    return len(parts) >= 2 and parts[0].isdigit() and len(parts[0]) == 4


__all__ = ["PresentationServiceImpl"]
