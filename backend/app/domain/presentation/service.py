"""Presentation 呈现层：结果 → ECharts 图表 spec / 表格 / xlsx / png。

- 图表规格是确定性的纯函数，前端直接用 ECharts 渲染；
- 归因结果（attribute）输出**贡献瀑布图**：正贡献向上、负贡献向下，末端给出
  合计，配合证据表可核对「Δ 是怎么被各维度成员拆掉的」；
- 导出层提供会话级 xlsx（多 Sheet）与图表 png；PNG 用 Pillow 在服务端渲染，
  不依赖浏览器（分享页/API 下载均可复现）。
"""

from __future__ import annotations

import math
import re
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from PIL import Image, ImageDraw, ImageFont

from app.domain.interfaces import ExecutionStepResult, PresentationService

_MAX_CHART_POINTS = 50
_MAX_WATERFALL_MEMBERS = 10
_INVALID_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_CANVAS_WIDTH = 1200
_CANVAS_HEIGHT = 720
_COLORS = ["#4c6ef5", "#12b886", "#fab005", "#e64980", "#7950f2", "#15aabf"]
_FONT_CANDIDATES = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)


class PresentationServiceImpl(PresentationService):
    def to_chart_spec(self, step_result: ExecutionStepResult) -> dict[str, Any]:
        """把已规整的步骤结果转成 ECharts option。

        规则（确定性）：
        - 归因结果 → 贡献瀑布图（按维度重要性选维度，成员按 |Δ| 排序）；
        - 时间/类别列作为 X 轴，数值列作为系列；
        - 无类别列时用行号；
        - 单类别 + 单数值且行数 ≤ 12 时前端可切换饼图（type 提示仍为 bar）。
        """
        if _is_attribution(step_result):
            # 筛选后周期数 <2 时不存在「变化」，不能把整期值画成贡献瀑布图。
            if _is_degraded_attribution(step_result):
                return _cross_section_spec(step_result)
            return _waterfall_spec(step_result)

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

    # ------------------------------------------------------------------
    # Excel 导出
    # ------------------------------------------------------------------
    def export_xlsx(self, step_result: ExecutionStepResult, target: Path) -> Path:
        return self.export_workbook([("分析结果", step_result)], target)

    def export_workbook(
        self,
        sheets: list[tuple[str, ExecutionStepResult]],
        target: Path,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> Path:
        """会话级导出：说明页 + 每个分析步骤一个 Sheet（证据表）。"""
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        workbook = Workbook()
        default = workbook.active
        workbook.remove(default)

        if metadata:
            info = workbook.create_sheet("会话说明")
            _append_row(info, ["项目", "值"])
            for key, value in metadata.items():
                # 元数据（如用户可控的会话标题）同样按不可信文本写入
                _append_row(info, [str(key), str(value)])
            info.column_dimensions["A"].width = 20
            info.column_dimensions["B"].width = 80
            for cell in info[1]:
                cell.font = Font(bold=True)

        used_titles: set[str] = {"会话说明"}
        for title, result in sheets:
            sheet_title = _sheet_title(str(title), used_titles)
            worksheet = workbook.create_sheet(sheet_title)
            columns = result.columns or (list(result.rows[0]) if result.rows else [])
            _append_row(worksheet, columns)
            for cell in worksheet[1]:
                cell.font = Font(bold=True)
            for row in result.rows:
                _append_row(worksheet, [_cell_value(row.get(column)) for column in columns])
            for index, column in enumerate(columns, start=1):
                worksheet.column_dimensions[get_column_letter(index)].width = min(
                    40, max(12, len(str(column)) + 4)
                )

        if not workbook.sheetnames:
            workbook.create_sheet("空结果")
        workbook.save(target)
        return target

    # ------------------------------------------------------------------
    # PNG 导出（服务端渲染，分享/API 下载可用）
    # ------------------------------------------------------------------
    def export_png(self, chart: Mapping[str, Any], target: Path, *, title: str = "") -> Path:
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new("RGB", (_CANVAS_WIDTH, _CANVAS_HEIGHT), "white")
        draw = ImageDraw.Draw(image)
        title_font = _load_font(28)
        label_font = _load_font(18)
        small_font = _load_font(14)

        heading = title or "dataagent 分析图表"
        draw.text((40, 24), heading, fill="#212529", font=title_font)
        option = chart.get("option") if isinstance(chart, Mapping) else None
        if not isinstance(option, Mapping):
            draw.text((40, 100), "该结果没有可导出的图表。", fill="#868e96", font=label_font)
            image.save(target, format="PNG")
            return target

        categories = _extract_categories(option)
        series = _extract_series(option)
        if not categories or not series:
            draw.text((40, 100), "该结果没有可导出的图表。", fill="#868e96", font=label_font)
            image.save(target, format="PNG")
            return target

        positions = _stack_positions(series, len(categories))
        visible = [index for index, item in enumerate(series) if not item["transparent"]]
        all_bounds = [
            bound
            for per_series in positions
            for pair in per_series
            if pair is not None
            for bound in pair
        ]
        if not all_bounds:
            draw.text((40, 100), "该结果没有可导出的数值。", fill="#868e96", font=label_font)
            image.save(target, format="PNG")
            return target

        left, right, top, bottom = 110, 50, 110, 130
        plot_width = _CANVAS_WIDTH - left - right
        plot_height = _CANVAS_HEIGHT - top - bottom
        minimum = min(0.0, min(all_bounds))
        maximum = max(0.0, max(all_bounds))
        if math.isclose(minimum, maximum):
            maximum = minimum + 1.0
        span = maximum - minimum

        def y_of(value: float) -> float:
            return top + plot_height - (value - minimum) / span * plot_height

        # 网格与 Y 轴刻度
        for index in range(5):
            value = minimum + span * index / 4
            y = y_of(value)
            draw.line((left, y, left + plot_width, y), fill="#e9ecef", width=1)
            draw.text((12, y - 9), _compact_number(value), fill="#868e96", font=small_font)

        baseline = y_of(0.0)
        draw.line((left, baseline, left + plot_width, baseline), fill="#495057", width=2)
        draw.line((left, top, left, top + plot_height), fill="#495057", width=1)

        group_width = plot_width / max(1, len(categories))
        visible_count = max(1, len(visible))
        bar_width = max(4.0, min(48.0, group_width / (visible_count + 0.6)))
        for category_index, category in enumerate(categories):
            group_left = left + category_index * group_width
            for visible_rank, series_index in enumerate(visible):
                pair = positions[series_index][category_index]
                if pair is None:
                    continue
                start, end = pair
                x = (
                    group_left
                    + group_width / 2
                    - (visible_count * bar_width) / 2
                    + visible_rank * bar_width
                )
                upper = min(y_of(start), y_of(end))
                lower = max(y_of(start), y_of(end))
                if lower - upper < 1:
                    lower = upper + 1
                color = series[series_index]["color"] or _COLORS[visible_rank % len(_COLORS)]
                draw.rectangle((x, upper, x + bar_width - 2, lower), fill=color)
            label = str(category)
            if len(label) > 14:
                label = label[:13] + "…"
            draw.text(
                (group_left + 4, top + plot_height + 12),
                label,
                fill="#495057",
                font=small_font,
            )

        # 图例（跳过瀑布图的透明辅助系列）
        legend_x = left
        for rank, series_index in enumerate(visible):
            item = series[series_index]
            color = item["color"] or _COLORS[rank % len(_COLORS)]
            draw.rectangle((legend_x, 74, legend_x + 14, 88), fill=color)
            draw.text((legend_x + 20, 70), str(item["name"]), fill="#495057", font=small_font)
            legend_x += 30 + len(str(item["name"])) * 14

        image.save(target, format="PNG")
        return target


# ---------------------------------------------------------------------------
# 图表工具
# ---------------------------------------------------------------------------


def _is_attribution(result: ExecutionStepResult) -> bool:
    columns = set(result.columns)
    return result.step_type == "attribute" or {
        "dimension",
        "member",
        "delta",
        "contribution",
    }.issubset(columns)


def _is_degraded_attribution(result: ExecutionStepResult) -> bool:
    """归因结果是否只有 1 个（或 0 个已确认）周期。

    编译器在每行输出 ``period_count``（筛选后的实际周期数）；它缺失时
    （手工构造的旧结果）保持原有瀑布图行为，不做降级推断。
    """
    if "period_count" not in result.columns:
        return False
    counts: list[int] = []
    for row in result.rows:
        value = row.get("period_count")
        if value is None:
            continue
        try:
            counts.append(int(value))
        except (TypeError, ValueError):
            continue
    return bool(counts) and max(counts) < 2


def _cross_section_spec(result: ExecutionStepResult) -> dict[str, Any]:
    """降级归因的截面柱状图：展示成员本期值，不表达「变化贡献」。"""
    grouped: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for row in result.rows:
        dimension = str(row.get("dimension") or "维度")
        grouped.setdefault(dimension, []).append(dict(row))
    if not grouped:
        return {
            "type": "bar",
            "option": {"xAxis": {"type": "category", "data": []}, "series": []},
        }

    def concentration(items: list[dict[str, Any]]) -> float:
        gross = sum(abs(_as_number(item.get("current_value")) or 0.0) for item in items)
        if gross <= 0:
            return 0.0
        return max(abs(_as_number(item.get("current_value")) or 0.0) for item in items) / gross

    dimension = max(grouped, key=lambda name: concentration(grouped[name]))
    items = sorted(
        grouped[dimension],
        key=lambda item: abs(_as_number(item.get("current_value")) or 0.0),
        reverse=True,
    )[:_MAX_WATERFALL_MEMBERS]
    period_count = max(
        (
            int(row.get("period_count"))
            for row in grouped[dimension]
            if row.get("period_count") is not None
        ),
        default=0,
    )
    members = [str(item.get("member") or "—") for item in items]
    values = [_as_number(item.get("current_value")) for item in items]
    option: dict[str, Any] = {
        "title": {
            "text": f"截面分布 · {dimension}（筛选后仅 {period_count} 个周期，不是变化贡献）",
            "left": "center",
            "top": 0,
        },
        "tooltip": {"trigger": "axis"},
        "grid": {"left": 16, "right": 24, "top": 56, "bottom": 16, "containLabel": True},
        "xAxis": {"type": "category", "data": members, "axisLabel": {"interval": 0}},
        "yAxis": {"type": "value"},
        "series": [{"name": "本期值", "type": "bar", "data": values}],
    }
    return {"type": "bar", "option": option}


def _waterfall_spec(result: ExecutionStepResult) -> dict[str, Any]:
    """贡献瀑布图：按维度重要性选维度，成员按 |Δ| 排序取前 10。"""
    grouped: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for row in result.rows:
        dimension = str(row.get("dimension") or "维度")
        grouped.setdefault(dimension, []).append(dict(row))
    if not grouped:
        return {
            "type": "waterfall",
            "option": {"xAxis": {"type": "category", "data": []}, "series": []},
        }

    def importance(items: list[dict[str, Any]]) -> float:
        # 「其他」只是尾部成员汇总桶，不参与维度重要性判断（与 insight 一致）。
        real_members = [item for item in items if str(item.get("member") or "") != "其他"]
        gross = sum(abs(_as_number(item.get("delta")) or 0.0) for item in items)
        if gross <= 0 or not real_members:
            return 0.0
        top = max(abs(_as_number(item.get("delta")) or 0.0) for item in real_members)
        return top / gross

    dimension = max(grouped, key=lambda name: (importance(grouped[name]), len(grouped[name])))
    all_items = sorted(
        grouped[dimension],
        key=lambda item: abs(_as_number(item.get("delta")) or 0.0),
        reverse=True,
    )
    # 合计以编译器输出的 dimension_delta 为准（全量成员上的总变化）
    total = _as_number(all_items[0].get("dimension_delta")) if all_items else None
    if total is None:
        total = sum(_as_number(item.get("delta")) or 0.0 for item in all_items)
    items = _waterfall_items(all_items, total)
    members = [str(item.get("member") or "—") for item in items]
    deltas = [_as_number(item.get("delta")) or 0.0 for item in items]

    categories = [*members, "合计"]
    helper: list[float | str] = []
    positive: list[float | str] = []
    negative: list[float | str] = []
    running = 0.0
    for delta in deltas:
        if delta >= 0:
            helper.append(round(running, 6))
            positive.append(round(delta, 6))
            negative.append("-")
            running += delta
        else:
            running += delta
            helper.append(round(running, 6))
            positive.append("-")
            negative.append(round(abs(delta), 6))
    helper.append(0.0)
    positive.append(round(total, 6) if total >= 0 else "-")
    negative.append(round(abs(total), 6) if total < 0 else "-")

    option: dict[str, Any] = {
        "title": {"text": f"贡献瀑布图 · {dimension}", "left": "center", "top": 0},
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"top": 28, "data": ["增加", "减少"]},
        "grid": {"left": 16, "right": 24, "top": 72, "bottom": 16, "containLabel": True},
        "xAxis": {"type": "category", "data": categories, "axisLabel": {"interval": 0}},
        "yAxis": {"type": "value"},
        "series": [
            {
                "name": "辅助",
                "type": "bar",
                "stack": "total",
                "itemStyle": {"color": "transparent"},
                "emphasis": {"itemStyle": {"color": "transparent"}},
                "data": helper,
                "silent": True,
            },
            {
                "name": "增加",
                "type": "bar",
                "stack": "total",
                "itemStyle": {"color": "#2f9e44"},
                "data": positive,
            },
            {
                "name": "减少",
                "type": "bar",
                "stack": "total",
                "itemStyle": {"color": "#e03131"},
                "data": negative,
            },
        ],
    }
    return {"type": "waterfall", "option": option}


def _waterfall_items(items: list[dict[str, Any]], total: float) -> list[dict[str, Any]]:
    """保证瀑布图柱子的累计值等于「合计」柱。

    - 成员数超过展示上限时，尾部成员合并成「其他」，而不是静默丢弃；
    - 传入结果本身不可加（旧数据/外部构造）时，用差额补一个「其他」桶，
      让图内自洽（证据表的可加性由编译器保证）。
    """
    deltas = [_as_number(item.get("delta")) or 0.0 for item in items]
    tolerance = 1e-6 * max(1, len(items)) + 1e-9
    if len(items) <= _MAX_WATERFALL_MEMBERS and math.isclose(
        sum(deltas), total, rel_tol=1e-9, abs_tol=tolerance
    ):
        return items
    kept = [item for item in items if str(item.get("member") or "") != "其他"][
        : _MAX_WATERFALL_MEMBERS - 1
    ]
    kept_delta = sum(_as_number(item.get("delta")) or 0.0 for item in kept)
    remainder = total - kept_delta
    dimension = str(items[0].get("dimension") or "") if items else ""
    other = {
        "dimension": dimension,
        "member": "其他",
        "delta": round(remainder, 6),
        "contribution": None,
    }
    return [*kept, other]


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


def _sheet_title(title: str, used: set[str]) -> str:
    cleaned = _INVALID_SHEET_CHARS.sub(" ", title).strip() or "分析结果"
    cleaned = cleaned[:31]
    candidate = cleaned
    index = 2
    while candidate in used:
        suffix = f"-{index}"
        candidate = f"{cleaned[: 31 - len(suffix)]}{suffix}"
        index += 1
    used.add(candidate)
    return candidate


def _cell_value(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        import json

        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


# CWE-1236：以 = + - @ 或控制字符开头的文本会被 Excel 解释为公式/特殊输入。
_FORMULA_RISK_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _append_row(worksheet: Any, values: list[Any]) -> None:
    """写入一行；对可能被 Excel 当成公式的文本强制标记为字符串类型。

    openpyxl 的 ``Cell.value`` 会把 ``=`` 开头的字符串自动识别为公式
    （``data_type='f'``）；这里在 append 之后把该单元格改回文本类型，
    保留原始取值同时确保下载方打开时不会执行公式。
    """
    worksheet.append(values)
    row_index = worksheet.max_row
    for column_index, value in enumerate(values, start=1):
        if isinstance(value, str) and value.startswith(_FORMULA_RISK_PREFIXES):
            worksheet.cell(row=row_index, column=column_index).data_type = "s"


# ---------------------------------------------------------------------------
# PNG 工具
# ---------------------------------------------------------------------------


def _load_font(size: int) -> ImageFont.ImageFont:
    for candidate in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _extract_categories(option: Mapping[str, Any]) -> list[Any]:
    axis = option.get("xAxis")
    if isinstance(axis, Mapping):
        data = axis.get("data")
        if isinstance(data, list):
            return data
    return []


def _extract_series(option: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = option.get("series")
    if not isinstance(raw, list):
        return []
    series: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "")
        style = item.get("itemStyle")
        color = None
        if isinstance(style, Mapping) and isinstance(style.get("color"), str):
            color = str(style["color"])
        data = item.get("data")
        if not isinstance(data, list):
            continue
        values = [_as_number(value) for value in data]
        if not any(value is not None for value in values):
            continue
        series.append(
            {
                "name": name,
                "values": values,
                "color": color,
                "transparent": name == "辅助" or color == "transparent",
                "stack": str(item.get("stack") or ""),
            }
        )
    return series


def _stack_positions(
    series: list[dict[str, Any]], category_count: int
) -> list[list[tuple[float, float] | None]]:
    """按 ECharts 的 stack 语义计算每个柱的 [底, 顶] 坐标。

    瀑布图的透明辅助系列携带累计起点，正/负贡献系列叠加在其上；
    普通柱状图的每个系列从 0 起画。
    """
    positions: list[list[tuple[float, float] | None]] = [[None] * category_count for _ in series]
    for category_index in range(category_count):
        running: dict[str, float] = {}
        for index, item in enumerate(series):
            value = item["values"][category_index] if category_index < len(item["values"]) else None
            if value is None:
                continue
            stack = item["stack"] or f"__series_{index}"
            start = running.get(stack, 0.0)
            end = start + float(value)
            running[stack] = end
            positions[index][category_index] = (start, end)
    return positions


def _compact_number(value: float) -> str:
    if abs(value) >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if abs(value) >= 1_000:
        return f"{value / 1_000:.1f}K"
    if value.is_integer():
        return str(int(value))
    return f"{value:.1f}"


__all__ = ["PresentationServiceImpl"]
