"""工作簿解析器注册表。"""

from __future__ import annotations

from app.domain.ingestion.parsers.base import (
    ArrowSheetStream,
    ArrowWorkbookParser,
    SheetStream,
    WorkbookParser,
)
from app.domain.ingestion.parsers.xlsx_openpyxl import OpenpyxlParser


def create_workbook_parser(mode: str = "auto") -> WorkbookParser:
    """按配置创建解析器。

    ``auto`` 优先 fastexcel（calamine Rust 内核 + Arrow 列式，大文件最快），
    缺失时回退 calamine，再回退 openpyxl。
    """
    if mode == "openpyxl":
        return OpenpyxlParser()
    if mode == "calamine":
        from app.domain.ingestion.parsers.xlsx_calamine import CalamineParser

        return CalamineParser()
    if mode == "fastexcel":
        from app.domain.ingestion.parsers.xlsx_fastexcel import FastexcelParser

        return FastexcelParser()
    if mode != "auto":
        raise ValueError(f"未知的 xlsx 解析器配置: {mode}")
    try:
        from app.domain.ingestion.parsers.xlsx_fastexcel import FastexcelParser

        return FastexcelParser()
    except ImportError:  # pragma: no cover - 取决于环境是否安装 fastexcel
        try:
            from app.domain.ingestion.parsers.xlsx_calamine import CalamineParser

            return CalamineParser()
        except ImportError:  # pragma: no cover
            return OpenpyxlParser()


__all__ = [
    "ArrowSheetStream",
    "ArrowWorkbookParser",
    "SheetStream",
    "WorkbookParser",
    "create_workbook_parser",
]
