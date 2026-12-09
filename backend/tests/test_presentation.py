"""B3 回归：导出 xlsx 的公式注入（CWE-1236）。

源数据单元格与会话标题以 ``=``、``+``、``-``、``@`` 开头时，
导出文件中必须是文本单元格，不得被 Excel 当作公式执行。
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook

from app.domain.interfaces import ExecutionStepResult
from app.domain.presentation import PresentationServiceImpl

FORMULA_VALUES = [
    "=1+1",
    '=HYPERLINK("http://example.invalid/x","点我")',
    "+1+1",
    "-1+1",
    "@SUM(A1:A2)",
]


def _result(rows: list[dict]) -> ExecutionStepResult:
    return ExecutionStepResult(
        step_id="step_1",
        sql="",
        rows=rows,
        row_count=len(rows),
        truncated=False,
        duration_ms=1,
        columns=["区域", "备注"],
        step_type="group_agg",
    )


def test_export_xlsx_formula_injection_is_written_as_text(tmp_path: Path) -> None:
    rows = [{"区域": value, "备注": value} for value in FORMULA_VALUES]
    target = tmp_path / "export.xlsx"
    PresentationServiceImpl().export_workbook(
        [("分析结果", _result(rows))],
        target,
        metadata={"会话标题": "=cmd|' /C calc'!A0", "说明": "正常文本"},
    )

    workbook = load_workbook(target, data_only=False)
    formula_cells = [
        cell.coordinate
        for worksheet in workbook.worksheets
        for row in worksheet.iter_rows()
        for cell in row
        if cell.data_type == "f"
    ]
    assert formula_cells == []

    sheet = workbook["分析结果"]
    exported = {sheet.cell(row=index, column=1).value for index in range(2, len(rows) + 2)}
    assert exported == set(FORMULA_VALUES)
    assert all(
        sheet.cell(row=index, column=1).data_type == "s" for index in range(2, len(rows) + 2)
    )

    info = workbook["会话说明"]
    title_cell = next(
        cell for row in info.iter_rows() for cell in row if cell.value == "=cmd|' /C calc'!A0"
    )
    assert title_cell.data_type == "s"


def test_export_xlsx_header_injection_is_text(tmp_path: Path) -> None:
    result = ExecutionStepResult(
        step_id="step_1",
        sql="",
        rows=[{"=恶意列": 1}],
        row_count=1,
        truncated=False,
        duration_ms=1,
        columns=["=恶意列"],
        step_type="group_agg",
    )
    target = tmp_path / "header.xlsx"
    PresentationServiceImpl().export_xlsx(result, target)

    workbook = load_workbook(target, data_only=False)
    sheet = workbook["分析结果"]
    assert sheet.cell(row=1, column=1).value == "=恶意列"
    assert sheet.cell(row=1, column=1).data_type == "s"
