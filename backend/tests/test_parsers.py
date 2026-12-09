"""工作簿解析器与表头识别测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from app.domain.ingestion.header import detect_header
from app.domain.ingestion.parsers import create_workbook_parser
from app.errors import ParseError
from tests.helpers import write_multi_sheet_workbook

PARSER_MODES = ["openpyxl", "calamine", "fastexcel"]


@pytest.mark.parametrize("mode", PARSER_MODES)
def test_iter_sheets_returns_all_sheets(mode: str, tmp_path: Path) -> None:
    path = write_multi_sheet_workbook(tmp_path / "multi.xlsx")
    parser = create_workbook_parser(mode)
    # 流式契约：处理完当前 Sheet 的行再请求下一个 Sheet（openpyxl read_only 限制）
    collected: list[tuple[str, list[list]]] = []
    for sheet in parser.iter_sheets(path):
        collected.append((sheet.name, list(sheet.rows)))
    assert [name for name, _rows in collected] == ["销售明细", "日期数据", "空表"]
    assert collected[0][1][0][:3] == ["月份", "区域", "渠道"]
    assert len(collected[0][1]) == 9  # 表头 + 8 行
    assert collected[2][1] == [["列1", "列2"]]


@pytest.mark.parametrize("mode", PARSER_MODES)
def test_parsers_report_hidden_sheets(mode: str, tmp_path: Path) -> None:
    path = tmp_path / "hidden.xlsx"
    workbook = Workbook()
    workbook.active.title = "可见"
    workbook.active.append(["a"])
    hidden = workbook.create_sheet("隐藏")
    hidden.append(["b"])
    hidden.sheet_state = "hidden"
    workbook.save(path)

    parser = create_workbook_parser(mode)
    sheets = {sheet.name: sheet for sheet in parser.iter_sheets(path)}
    assert sheets["隐藏"].hidden is True
    assert sheets["可见"].hidden is False


@pytest.mark.parametrize("mode", PARSER_MODES)
def test_corrupt_file_raises_parse_error(mode: str, tmp_path: Path) -> None:
    path = tmp_path / "broken.xlsx"
    path.write_bytes(b"not a real xlsx")
    parser = create_workbook_parser(mode)
    with pytest.raises(ParseError):
        list(parser.iter_sheets(path))


def test_unknown_parser_mode_rejected() -> None:
    with pytest.raises(ValueError):
        create_workbook_parser("nope")


# ---------------------------------------------------------------------------
# 表头识别
# ---------------------------------------------------------------------------


def test_detect_simple_header() -> None:
    decision = detect_header([["月份", "区域"], ["2026-01", "华东"]])
    assert decision.header_index == 0
    assert decision.columns == ["月份", "区域"]
    assert decision.skipped_rows == 0


def test_detect_title_row() -> None:
    decision = detect_header(
        [["2026 年销售明细"], ["月份", "区域", "收入"], ["2026-01", "华东", 100]]
    )
    assert decision.header_index == 1
    assert decision.columns == ["月份", "区域", "收入"]
    assert decision.skipped_rows == 1
    assert any("标题" in warning for warning in decision.warnings)


def test_detect_headerless_numeric_matrix() -> None:
    decision = detect_header([[1, 2, 3], [4, 5, 6], [7, 8, 9]])
    assert decision.header_index is None
    assert decision.columns == ["列1", "列2", "列3"]
    assert any("未检测到表头" in warning for warning in decision.warnings)


def test_numeric_year_headers_are_treated_as_header() -> None:
    decision = detect_header([[2024, 2025], [100, 200]])
    assert decision.header_index == 0
    assert decision.columns == ["2024", "2025"]


def test_empty_and_duplicate_header_cells_get_names() -> None:
    decision = detect_header([["区域", None, "区域"], ["华东", "x", "华南"]])
    assert decision.columns == ["区域", "列2", "区域_2"]


def test_multilevel_header_warning() -> None:
    decision = detect_header([["2026年", "2026年"], ["收入", "成本"], [100, 50]])
    assert any("多级表头" in warning for warning in decision.warnings)


def test_worksheet_roundtrip(tmp_path: Path) -> None:
    """确保 openpyxl 写/读路径在测试环境中稳定。"""
    path = tmp_path / "roundtrip.xlsx"
    workbook = Workbook()
    workbook.active.append(["a", "b"])
    workbook.save(path)
    loaded = load_workbook(path, read_only=True, data_only=True)
    assert loaded.active.max_row == 1
    loaded.close()
