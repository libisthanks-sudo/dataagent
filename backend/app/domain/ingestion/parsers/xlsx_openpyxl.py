"""基于 openpyxl(read_only) 的流式 xlsx 解析器。

read_only 模式不构建完整单元格对象树，50MB 级文件内存占用可控。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.workbook.workbook import Workbook

from app.domain.ingestion.parsers.base import SheetStream
from app.errors import ParseError


class OpenpyxlParser:
    name = "openpyxl"

    def iter_sheets(self, path: Path) -> Iterator[SheetStream]:
        try:
            workbook: Workbook = load_workbook(filename=str(path), read_only=True, data_only=True)
        except Exception as exc:  # openpyxl 对损坏文件抛出多种异常
            raise ParseError(
                "Excel 文件无法打开或已损坏，请确认是有效的 .xlsx 文件",
                details={"reason": str(exc)},
            ) from exc
        try:
            for worksheet in workbook.worksheets:
                yield SheetStream(
                    name=worksheet.title,
                    rows=self._iter_rows(worksheet),
                    hidden=getattr(worksheet, "sheet_state", "visible") != "visible",
                )
        finally:
            workbook.close()

    @staticmethod
    def _iter_rows(worksheet: Any) -> Iterator[list[Any]]:
        for row in worksheet.iter_rows(values_only=True):
            yield list(row)
