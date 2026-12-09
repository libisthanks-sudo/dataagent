"""可插拔工作簿解析器接口。

MVP 默认 ``openpyxl(read_only)`` 流式解析；``calamine``（Rust 实现）作为
加速实现可一键切换（配置 ``DATAAGENT_XLSX_PARSER``），上层采集逻辑不变。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(slots=True)
class SheetStream:
    """一个 Sheet 的行流（含表头候选行）。

    流式契约：调用方必须先消费完当前 ``rows``，再请求迭代器的下一个 Sheet；
    openpyxl read_only 模式下工作簿在迭代期间保持打开。
    """

    name: str
    rows: Iterator[list[Any]]
    hidden: bool = False


class WorkbookParser(Protocol):
    """工作簿解析器协议（xlsx）。"""

    name: str

    def iter_sheets(self, path: Path) -> Iterator[SheetStream]: ...


__all__ = ["SheetStream", "WorkbookParser"]
