"""工作簿解析器注册表。"""

from __future__ import annotations

from app.domain.ingestion.parsers.base import SheetStream, WorkbookParser
from app.domain.ingestion.parsers.xlsx_openpyxl import OpenpyxlParser


def create_workbook_parser(mode: str = "auto") -> WorkbookParser:
    """按配置创建解析器；``auto`` 优先 calamine，缺失时回退 openpyxl。"""
    if mode == "openpyxl":
        return OpenpyxlParser()
    if mode == "calamine":
        from app.domain.ingestion.parsers.xlsx_calamine import CalamineParser

        return CalamineParser()
    if mode != "auto":
        raise ValueError(f"未知的 xlsx 解析器配置: {mode}")
    try:
        from app.domain.ingestion.parsers.xlsx_calamine import CalamineParser

        return CalamineParser()
    except ImportError:  # pragma: no cover - 取决于环境是否安装 calamine
        return OpenpyxlParser()


__all__ = ["SheetStream", "WorkbookParser", "create_workbook_parser"]
