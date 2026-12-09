"""可插拔工作簿解析器接口。

MVP 默认 ``openpyxl(read_only)`` 流式解析；``calamine``（Rust 实现）作为
加速实现可一键切换（配置 ``DATAAGENT_XLSX_PARSER``），上层采集逻辑不变。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pyarrow as pa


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


@dataclass(slots=True)
class ArrowSheetStream:
    """列式快速路径的单 Sheet 快照。

    ``scan_rows`` 是表头识别需要的原始前若干非空行（已经过轻量 XML 扫描，
    不触发整表 Python 物化）；``read_arrow`` 按识别出的表头行加载整表为
    Arrow Table（表头行之前的行自动跳过，不做逐单元格 Python 转换）。
    """

    name: str
    hidden: bool
    leading_empty_rows: int
    scan_rows: list[list[Any]]
    # scan_rows 每行在 Sheet 中的 0-based 绝对行号（用于把表头下标换算给 fastexcel）
    absolute_row_numbers: list[int]
    read_arrow: Callable[[int | None, int], pa.Table]


class ArrowWorkbookParser(Protocol):
    """可提供 Arrow 列式读取能力的 xlsx 解析器（可选加速路径）。"""

    name: str

    def iter_arrow_sheets(self, path: Path, *, scan_rows: int) -> Iterator[ArrowSheetStream]: ...


__all__ = ["ArrowSheetStream", "ArrowWorkbookParser", "SheetStream", "WorkbookParser"]
