"""Ingestion 领域服务集成测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from app.domain.ingestion import IngestionServiceImpl
from app.domain.interfaces import DatasetSource
from app.domain.semantics import SemanticsServiceImpl
from app.errors import ParseError, UnsupportedMediaTypeError
from app.storage.local import LocalStorage
from tests.conftest import build_settings
from tests.helpers import (
    write_csv,
    write_dirty_workbook,
    write_multi_sheet_workbook,
    write_numeric_dates_workbook,
    write_sales_workbook,
)


def _pipeline(tmp_path: Path, **overrides):
    settings = build_settings(tmp_path, **overrides)
    storage = LocalStorage(settings.storage_dir)
    semantics = SemanticsServiceImpl(settings)
    return storage, IngestionServiceImpl(storage, semantics, settings), settings


def _ingest(storage, ingestion, path: Path, file_type: str):
    stored = storage.save_upload(
        path.open("rb"), suffix=f".{file_type}", max_bytes=50 * 1024 * 1024
    )
    return ingestion.build_dataset(
        DatasetSource(
            owner_id="u1",
            name=path.stem,
            original_filename=path.name,
            file_type=file_type,
            upload_path=stored.path,
        )
    )


@pytest.mark.parametrize("mode", ["openpyxl", "calamine", "fastexcel"])
def test_ingest_sales_workbook(mode: str, tmp_path: Path) -> None:
    storage, ingestion, settings = _pipeline(tmp_path, xlsx_parser=mode)
    path = write_sales_workbook(tmp_path / "sales.xlsx")

    result = _ingest(storage, ingestion, path, "xlsx")

    assert len(result.dataset.tables) == 1
    table = result.dataset.tables[0]
    assert table.name == "销售明细"
    assert table.row_count == 8
    assert [column["name"] for column in table.columns][:3] == ["月份", "区域", "渠道"]
    assert table.parquet_path.exists() and table.parquet_path.stat().st_size > 0
    assert result.parse_report["parser"] == mode
    assert result.parse_report["total_rows"] == 8
    assert len(result.profiles) == 1
    # 原始文件已归位到数据集目录，上传暂存区清空
    dataset_dir = settings.storage_dir / "datasets" / result.dataset.dataset_id
    assert (dataset_dir / "original.xlsx").exists()
    assert list((settings.storage_dir / "uploads").iterdir()) == []


def test_ingest_multi_sheet_skips_empty(tmp_path: Path) -> None:
    storage, ingestion, _ = _pipeline(tmp_path)
    path = write_multi_sheet_workbook(tmp_path / "multi.xlsx")
    result = _ingest(storage, ingestion, path, "xlsx")

    assert [table.name for table in result.dataset.tables] == ["销售明细", "日期数据"]
    empty_report = [item for item in result.parse_report["tables"] if item["name"] == "空表"]
    assert empty_report and empty_report[0]["skipped"] is True
    assert any("无数据行" in warning for warning in result.parse_report["warnings"])


@pytest.mark.parametrize("mode", ["openpyxl", "calamine", "fastexcel"])
def test_ingest_skips_hidden_sheet(mode: str, tmp_path: Path) -> None:
    """隐藏 Sheet 不应被当成数据集表（两类解析器行为一致）。"""
    storage, ingestion, _ = _pipeline(tmp_path, xlsx_parser=mode)
    path = tmp_path / "hidden.xlsx"
    workbook = Workbook()
    workbook.active.title = "销售"
    workbook.active.append(["月份", "收入"])
    for index in range(3):
        workbook.active.append([f"2026-0{index + 1}", 100 + index])
    hidden = workbook.create_sheet("隐藏")
    hidden.append(["秘密", "值"])
    hidden.append(["x", 1])
    hidden.sheet_state = "hidden"
    workbook.save(path)

    result = _ingest(storage, ingestion, path, "xlsx")

    assert [table.name for table in result.dataset.tables] == ["销售"]
    hidden_report = [item for item in result.parse_report["tables"] if item["name"] == "隐藏"]
    assert hidden_report and hidden_report[0]["hidden"] is True
    assert hidden_report[0]["skipped"] is True


def test_ingest_title_row(tmp_path: Path) -> None:
    storage, ingestion, _ = _pipeline(tmp_path)
    path = write_sales_workbook(tmp_path / "title.xlsx", title_row=True)
    result = _ingest(storage, ingestion, path, "xlsx")
    assert any("标题" in warning for warning in result.parse_report["warnings"])
    assert result.dataset.tables[0].row_count == 8
    assert result.dataset.tables[0].columns[0]["name"] == "月份"


def test_ingest_csv(tmp_path: Path) -> None:
    storage, ingestion, _ = _pipeline(tmp_path)
    path = write_csv(tmp_path / "sales.csv")
    result = _ingest(storage, ingestion, path, "csv")
    table = result.dataset.tables[0]
    assert table.row_count == 3
    assert [column["name"] for column in table.columns] == [
        "月份",
        "区域",
        "渠道",
        "收入",
        "订单数",
    ]
    assert result.parse_report["parser"] == "duckdb-csv"
    assert result.parse_report["encoding"] == "utf-8"
    assert table.parquet_path.exists()


def test_ingest_gbk_csv(tmp_path: Path) -> None:
    storage, ingestion, _ = _pipeline(tmp_path)
    path = write_csv(tmp_path / "sales_gbk.csv", encoding="gb18030")
    result = _ingest(storage, ingestion, path, "csv")
    assert result.parse_report["encoding"] == "gb18030"
    assert result.dataset.tables[0].columns[1]["name"] == "区域"


def test_numeric_date_column_detected(tmp_path: Path) -> None:
    storage, ingestion, _ = _pipeline(tmp_path)
    path = write_numeric_dates_workbook(tmp_path / "dates.xlsx")
    result = _ingest(storage, ingestion, path, "xlsx")
    column = result.dataset.tables[0].columns[0]
    assert column["name"] == "日期"
    assert column["temporal_format"] == "YYYYMMDD"


def test_dirty_column_above_threshold_fails(tmp_path: Path) -> None:
    storage, ingestion, settings = _pipeline(tmp_path, infer_sample_rows=3)
    path = write_dirty_workbook(tmp_path / "dirty.xlsx", bad_after=3)
    with pytest.raises(ParseError) as exc_info:
        _ingest(storage, ingestion, path, "xlsx")
    assert exc_info.value.details["column"] == "收入"
    # 失败后不残留上传文件与数据集目录
    assert list((settings.storage_dir / "uploads").iterdir()) == []
    datasets_dir = settings.storage_dir / "datasets"
    assert not datasets_dir.exists() or list(datasets_dir.iterdir()) == []


def test_dirty_column_below_threshold_warns(tmp_path: Path) -> None:
    storage, ingestion, _ = _pipeline(tmp_path, infer_sample_rows=3)
    path = write_dirty_workbook(tmp_path / "slightly_dirty.xlsx", bad_after=1)
    result = _ingest(storage, ingestion, path, "xlsx")
    assert result.dataset.tables[0].row_count == 10
    assert any("已置空" in warning for warning in result.parse_report["warnings"])


def test_rejects_non_zip_xlsx(tmp_path: Path) -> None:
    storage, ingestion, settings = _pipeline(tmp_path)
    path = tmp_path / "fake.xlsx"
    path.write_bytes(b"not a zip at all")
    stored = storage.save_upload(path.open("rb"), suffix=".xlsx", max_bytes=1024)
    with pytest.raises(UnsupportedMediaTypeError):
        ingestion.build_dataset(
            DatasetSource(
                owner_id="u1",
                name="fake",
                original_filename="fake.xlsx",
                file_type="xlsx",
                upload_path=stored.path,
            )
        )
    assert list((settings.storage_dir / "uploads").iterdir()) == []


def test_header_only_workbook_rejected(tmp_path: Path) -> None:
    from openpyxl import Workbook

    storage, ingestion, _ = _pipeline(tmp_path)
    path = tmp_path / "empty.xlsx"
    workbook = Workbook()
    workbook.active.append(["月份", "收入"])
    workbook.save(path)
    with pytest.raises(ParseError, match="没有可解析的数据行"):
        _ingest(storage, ingestion, path, "xlsx")


def test_parse_file_summary(tmp_path: Path) -> None:
    _storage, ingestion, _ = _pipeline(tmp_path)
    xlsx_path = write_sales_workbook(tmp_path / "summary.xlsx")
    infos = ingestion.parse_file(xlsx_path)
    assert infos[0].name == "销售明细"
    assert infos[0].row_count == 8
    assert infos[0].column_count == 8

    csv_path = write_csv(tmp_path / "summary.csv")
    csv_infos = ingestion.parse_file(csv_path)
    assert csv_infos[0].row_count == 3
    assert csv_infos[0].column_count == 5


def test_auto_parser_uses_fastexcel_arrow_fast_path(tmp_path: Path) -> None:
    """B4：默认 auto 走 fastexcel 列式快速路径（SLO 主路径）。"""
    storage, ingestion, _ = _pipeline(tmp_path)
    path = write_sales_workbook(tmp_path / "sales.xlsx")
    result = _ingest(storage, ingestion, path, "xlsx")
    assert result.parse_report["parser"] == "fastexcel"
    assert result.parse_report["tables"][0]["parser"] == "fastexcel"
    assert result.dataset.tables[0].row_count == 8


def test_coerce_arrow_column_integral_double_and_dirty_strings() -> None:
    """B4：列式规整保持旧口径（整数值 double → int；脏值精确计数）。"""
    import pyarrow as pa

    from app.domain.ingestion.type_inference import InferredColumn, coerce_arrow_column

    integral = pa.array([1.0, 2.0, None], type=pa.float64())
    array, failed, tried, _ = coerce_arrow_column(InferredColumn("x", "int"), integral)
    assert array.type == pa.int64()
    assert array.to_pylist() == [1, 2, None]
    assert failed == 0 and tried == 0

    dirty = pa.array(["1", "2", "不是数字"], type=pa.string())
    array, failed, tried, examples = coerce_arrow_column(InferredColumn("x", "int"), dirty)
    assert array.to_pylist() == [1, 2, None]
    assert failed == 1 and tried == 3
    assert examples == ["不是数字"]


def test_fastexcel_path_skips_physical_blank_rows(tmp_path: Path) -> None:
    """B4：fastexcel 会为行号空洞补空行；必须按旧口径过滤，不影响结果。"""
    from openpyxl import Workbook

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.cell(row=3, column=1, value="月份")
    worksheet.cell(row=3, column=2, value="收入")
    worksheet.cell(row=4, column=1, value="2026-01")
    worksheet.cell(row=4, column=2, value=100)
    worksheet.cell(row=6, column=1, value="2026-02")
    worksheet.cell(row=6, column=2, value=200)
    path = tmp_path / "gap.xlsx"
    workbook.save(path)

    storage, ingestion, _ = _pipeline(tmp_path)
    result = _ingest(storage, ingestion, path, "xlsx")
    table = result.dataset.tables[0]
    assert table.row_count == 2
    assert result.parse_report["parser"] == "fastexcel"
    assert any("空行" in warning for warning in result.parse_report["warnings"])
