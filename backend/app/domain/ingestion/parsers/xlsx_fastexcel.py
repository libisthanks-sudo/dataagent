"""基于 fastexcel（calamine Rust 内核）的 xlsx 解析器。

两种读取模式：

1. **Arrow 快速路径**（``iter_arrow_sheets``）：先用轻量 XML 扫描拿到表头候选行
   （只解压 Sheet 的前若干行，不物化整表），再由 fastexcel 一次性把整表读成
   Arrow 列式数据。高密度大文件（数十万行 × 十余列）相比逐单元格 Python
   转换可省下数秒，是上传解析 SLO 的主路径。
2. **行流接口**（``iter_sheets``）：兼容旧 ``WorkbookParser`` 协议，供
   ``parse_file`` 诊断摘要使用；小文件开销可接受。

安全/正确性约定：
- 共享字符串只在表头扫描需要时按需解析，遇到需要的下标即提前结束；
- fastexcel 的类型推断使用 ``schema_sample_rows=None`` 全列扫描，
  避免「前 1000 行干净、后面出现脏值」被静默转成 null；
- 文本单元格中的前导 ``=`` 等公式风险由导出层处理，与解析层无关。
"""

from __future__ import annotations

import contextlib
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pyarrow as pa

from app.domain.ingestion.parsers.base import ArrowSheetStream, SheetStream
from app.errors import ParseError

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_SHARED_STRINGS_PART = "xl/sharedStrings.xml"
_MAX_SHARED_INDEX = 5_000_000


@dataclass(frozen=True, slots=True)
class _SheetPart:
    name: str
    path: str
    hidden: bool


class _SharedStrings:
    """按需解析 sharedStrings.xml，只保留表头扫描用到的下标。"""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self._archive = archive
        self._cache: dict[int, str] = {}
        self._fully_parsed = False

    def resolve(self, indices: set[int]) -> dict[int, str]:
        missing = {index for index in indices if index not in self._cache}
        if missing and not self._fully_parsed:
            self._parse(missing)
        return {index: self._cache.get(index, "") for index in indices}

    def _parse(self, wanted: set[int]) -> None:
        try:
            handle = self._archive.open(_SHARED_STRINGS_PART)
        except KeyError:  # 没有共享字符串表：调用方按空串处理
            self._fully_parsed = True
            return
        index = 0
        with handle:
            for _event, elem in ET.iterparse(handle, events=("end",)):
                if elem.tag != f"{_NS}si":
                    continue
                if index in wanted:
                    self._cache[index] = "".join(text.text or "" for text in elem.iter(f"{_NS}t"))
                index += 1
                elem.clear()
                if wanted <= self._cache.keys():
                    return
        self._fully_parsed = True


class FastexcelParser:
    name = "fastexcel"

    # ------------------------------------------------------------------
    # 行流接口（兼容 WorkbookParser，parse_file 诊断用）
    # ------------------------------------------------------------------
    def iter_sheets(self, path: Path) -> Iterator[SheetStream]:
        reader = _read_workbook(path)
        for name in reader.sheet_names:
            try:
                sheet = reader.load_sheet(
                    name,
                    header_row=None,
                    whitespace_as_null=True,
                    schema_sample_rows=1000,
                )
                table = sheet.to_arrow()
                hidden = str(getattr(sheet, "visible", "visible")) != "visible"
            except Exception as exc:
                raise ParseError(
                    f"Excel 文件无法打开或已损坏，请确认是有效的 .xlsx 文件：{exc}"
                ) from exc
            rows = (
                [record.get(column) for column in table.column_names]
                for record in table.to_pylist()
            )
            yield SheetStream(name=name, rows=rows, hidden=hidden)

    # ------------------------------------------------------------------
    # Arrow 快速路径
    # ------------------------------------------------------------------
    def iter_arrow_sheets(self, path: Path, *, scan_rows: int) -> Iterator[ArrowSheetStream]:
        reader = _read_workbook(path)
        try:
            archive = zipfile.ZipFile(path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ParseError(
                "Excel 文件无法打开或已损坏，请确认是有效的 .xlsx 文件",
                details={"reason": str(exc)},
            ) from exc

        with archive:
            parts = _workbook_sheet_parts(archive)
            shared = _SharedStrings(archive)
            for part in parts:
                leading, rows, absolute_rows = _scan_header_rows(
                    archive, part.path, scan_rows=scan_rows, shared=shared
                )

                def read_arrow(
                    header_row: int | None,
                    column_count: int,
                    _name: str = part.name,
                ) -> pa.Table:
                    return _load_arrow(reader, _name, header_row, column_count)

                yield ArrowSheetStream(
                    name=part.name,
                    hidden=part.hidden,
                    leading_empty_rows=leading,
                    scan_rows=rows,
                    absolute_row_numbers=absolute_rows,
                    read_arrow=read_arrow,
                )


def _read_workbook(path: Path) -> Any:
    try:
        import fastexcel
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的明确报错
        raise ParseError("未安装 fastexcel，无法使用 fastexcel 解析器") from exc
    try:
        return fastexcel.read_excel(str(path))
    except Exception as exc:
        raise ParseError(
            "Excel 文件无法打开或已损坏，请确认是有效的 .xlsx 文件",
            details={"reason": str(exc)},
        ) from exc


def _load_arrow(reader: Any, name: str, header_row: int | None, column_count: int) -> pa.Table:
    try:
        batch = reader.load_sheet(
            name,
            header_row=header_row,
            use_columns=list(range(max(1, column_count))),
            eager=True,
            schema_sample_rows=None,
            dtype_coercion="coerce",
            whitespace_as_null=True,
            skip_whitespace_tail_rows=True,
            unnamed_column_prefix="列",
        )
    except Exception as exc:
        raise ParseError(f"Sheet「{name}」解析失败：{exc}", details={"sheet": name}) from exc
    return pa.Table.from_batches([batch])


# ---------------------------------------------------------------------------
# 轻量 XML 扫描：表头候选行
# ---------------------------------------------------------------------------


def _workbook_sheet_parts(archive: zipfile.ZipFile) -> list[_SheetPart]:
    try:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    except KeyError as exc:
        raise ParseError("Excel 文件缺少 workbook 结构，无法解析") from exc
    except ET.ParseError as exc:
        raise ParseError(
            "Excel 文件 workbook 结构损坏，无法解析", details={"reason": str(exc)}
        ) from exc

    targets = {
        str(rel.get("Id")): _normalize_part_path(str(rel.get("Target") or ""))
        for rel in relationships.iter(f"{_PKG_REL_NS}Relationship")
    }
    sheets_node = workbook.find(f"{_NS}sheets")
    if sheets_node is None:
        return []
    parts: list[_SheetPart] = []
    for sheet in sheets_node.findall(f"{_NS}sheet"):
        name = str(sheet.get("name") or "")
        target = targets.get(str(sheet.get(f"{_REL_NS}id") or ""), "")
        if not name or not target:
            continue
        state = str(sheet.get("state") or "visible")
        parts.append(
            _SheetPart(
                name=name,
                path=target,
                hidden=state in {"hidden", "veryHidden"},
            )
        )
    return parts


def _normalize_part_path(target: str) -> str:
    if not target:
        return ""
    if target.startswith("/"):
        return target.lstrip("/")
    return "xl/" + target.lstrip("./")


def _scan_header_rows(
    archive: zipfile.ZipFile,
    path: str,
    *,
    scan_rows: int,
    shared: _SharedStrings,
) -> tuple[int, list[list[Any]], list[int]]:
    """读取前 ``scan_rows`` 个非空行（raw 值），不物化整表。"""
    rows: list[list[Any]] = []
    absolute_rows: list[int] = []
    leading_empty = 0
    seen_non_empty = False
    pending_shared: set[int] = set()
    row_index = 0
    try:
        handle = archive.open(path)
    except KeyError:  # pragma: no cover - workbook 关系完整时不会发生
        return 0, [], []
    with handle:
        for _event, elem in ET.iterparse(handle, events=("end",)):
            if elem.tag != f"{_NS}row":
                continue
            declared = elem.get("r")
            if declared is not None:
                with contextlib.suppress(ValueError):
                    row_index = int(declared) - 1
            values = _row_values(elem, pending_shared)
            row_index += 1
            elem.clear()
            if not _row_values_empty(values):
                rows.append(values)
                absolute_rows.append(row_index - 1)
                seen_non_empty = True
            elif not seen_non_empty:
                leading_empty += 1
            if len(rows) >= scan_rows:
                break
    if pending_shared:
        resolved = shared.resolve(pending_shared)
        for row in rows:
            for index, value in enumerate(row):
                if isinstance(value, _SharedRef):
                    row[index] = resolved.get(value.index, "")
    return leading_empty, rows, absolute_rows


@dataclass(frozen=True, slots=True)
class _SharedRef:
    index: int


def _row_values(elem: ET.Element, pending_shared: set[int]) -> list[Any]:
    cells: dict[int, Any] = {}
    width = 0
    for cell in elem.findall(f"{_NS}c"):
        column = _column_index(str(cell.get("r") or ""))
        width = max(width, column + 1)
        cells[column] = _cell_raw_value(cell, pending_shared)
    return [cells.get(index) for index in range(width)]


def _cell_raw_value(cell: ET.Element, pending_shared: set[int]) -> Any:
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(text.text or "" for text in cell.iter(f"{_NS}t"))
    value_node = cell.find(f"{_NS}v")
    if value_node is None or value_node.text is None:
        return None
    text = value_node.text
    if kind == "s":
        try:
            index = int(text)
        except ValueError:
            return text
        if 0 <= index <= _MAX_SHARED_INDEX:
            pending_shared.add(index)
            return _SharedRef(index)
        return ""
    if kind == "b":
        return text.strip() in {"1", "true", "TRUE"}
    if kind in {"str", "e", "d"}:
        return text
    return _parse_number(text)


def _parse_number(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        if any(char in stripped for char in (".", "e", "E")):
            return float(stripped)
        return int(stripped)
    except ValueError:
        return stripped


def _column_index(reference: str) -> int:
    index = 0
    for char in reference:
        if "A" <= char <= "Z":
            index = index * 26 + (ord(char) - ord("A") + 1)
        elif "a" <= char <= "z":
            index = index * 26 + (ord(char) - ord("a") + 1)
        else:
            break
    return max(0, index - 1)


def _row_values_empty(values: list[Any]) -> bool:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return False
    return True


__all__ = ["ArrowSheetStream", "FastexcelParser"]
