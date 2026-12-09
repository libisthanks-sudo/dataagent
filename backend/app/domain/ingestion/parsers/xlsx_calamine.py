"""基于 python-calamine 的 xlsx 解析器（可选加速实现）。

calamine 为 Rust 实现，大文件解析显著快于 openpyxl；接口与
``OpenpyxlParser`` 完全一致，切换不改上层代码。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from app.domain.ingestion.parsers.base import SheetStream
from app.errors import ParseError


class CalamineParser:
    name = "calamine"

    def iter_sheets(self, path: Path) -> Iterator[SheetStream]:
        try:
            import python_calamine
            from python_calamine import CalamineWorkbook
        except ImportError as exc:  # pragma: no cover - 依赖缺失时的明确报错
            raise ParseError("未安装 python-calamine，无法使用 calamine 解析器") from exc

        try:
            workbook = CalamineWorkbook.from_path(str(path))
        except Exception as exc:
            raise ParseError(
                "Excel 文件无法打开或已损坏，请确认是有效的 .xlsx 文件",
                details={"reason": str(exc)},
            ) from exc

        # 可见性元数据（python-calamine 0.4+）；旧版本无该属性时按全部可见处理。
        visible_enum = getattr(python_calamine, "SheetVisibleEnum", None)
        hidden_by_name: dict[str, bool] = {}
        for item in getattr(workbook, "sheets_metadata", None) or []:
            name = getattr(item, "name", "")
            visible = getattr(item, "visible", None)
            if not name or visible is None:
                continue
            if visible_enum is not None:
                hidden_by_name[name] = visible != visible_enum.Visible
            else:  # pragma: no cover - 仅兼容旧版 calamine
                hidden_by_name[name] = str(visible).lower().endswith("hidden")

        for name in workbook.sheet_names:
            yield SheetStream(
                name=name,
                rows=self._iter_sheet_rows(workbook, name),
                hidden=hidden_by_name.get(name, False),
            )

    @staticmethod
    def _iter_sheet_rows(workbook: Any, name: str) -> Iterator[list[Any]]:
        sheet = workbook.get_sheet_by_name(name)
        # iter_rows 逐行返回，避免一次性构建整表 Python 列表（内存更友好）
        if hasattr(sheet, "iter_rows"):
            yield from sheet.iter_rows()
            return
        try:
            values = sheet.to_python(skip_empty_area=True)
        except TypeError:  # 兼容旧版 python-calamine 的参数差异
            values = sheet.to_python()
        yield from values
