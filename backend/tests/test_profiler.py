"""列画像器测试（semantic_type / metric_kind / 时间 / 枚举 / 采样）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from app.domain.ingestion import IngestionServiceImpl
from app.domain.interfaces import DatasetSource, TableProfileData
from app.domain.semantics import SemanticsServiceImpl
from app.storage.local import LocalStorage
from tests.conftest import build_settings
from tests.helpers import (
    write_sales_workbook,
    write_serial_dates_workbook,
    write_typed_dates_workbook,
)


def _profile_workbook(tmp_path: Path, path: Path, **overrides) -> list[TableProfileData]:
    settings = build_settings(tmp_path, **overrides)
    storage = LocalStorage(settings.storage_dir)
    semantics = SemanticsServiceImpl(settings)
    ingestion = IngestionServiceImpl(storage, semantics, settings)
    stored = storage.save_upload(path.open("rb"), suffix=path.suffix, max_bytes=50 * 1024 * 1024)
    result = ingestion.build_dataset(
        DatasetSource(
            owner_id="u1",
            name=path.stem,
            original_filename=path.name,
            file_type=path.suffix.lstrip("."),
            upload_path=stored.path,
        )
    )
    return result.profiles


def _by_name(profiles: list[TableProfileData]) -> dict[str, dict]:
    table = profiles[0]
    return {column.column_name: column.profile for column in table.columns}


def test_semantic_types_and_metrics(tmp_path: Path) -> None:
    path = write_sales_workbook(tmp_path / "sales.xlsx")
    profiles = _profile_workbook(tmp_path, path)
    columns = _by_name(profiles)

    assert columns["月份"]["semantic_type"] == "temporal"
    assert columns["月份"]["temporal"]["format"] == "YYYY-MM"
    assert columns["月份"]["temporal"]["granularity"] == "month"
    assert columns["月份"]["temporal"]["period_count"] == 4
    assert columns["月份"]["temporal"]["min"] == "2026-01"
    assert columns["月份"]["temporal"]["max"] == "2026-04"

    assert columns["区域"]["semantic_type"] == "categorical"
    assert {item["value"] for item in columns["区域"]["categorical"]["values"]} == {
        "华东",
        "华南",
        "华北",
    }
    assert columns["区域"]["categorical"]["truncated"] is False

    assert columns["收入"]["semantic_type"] == "metric"
    assert columns["收入"]["metric"]["metric_kind"] == "summable"
    assert columns["收入"]["metric"]["unit_guess"] == "amount"
    assert columns["收入"]["numeric"]["max"] == 12500.5
    assert columns["收入"]["null_rate"] == 0

    assert columns["订单数"]["metric"]["unit_guess"] == "count"
    assert columns["单价"]["metric"]["metric_kind"] == "avg"
    assert columns["利润率"]["metric"]["metric_kind"] == "ratio"
    assert columns["利润率"]["metric"]["unit_guess"] == "percentage"


def test_synonyms_in_profile(tmp_path: Path) -> None:
    path = write_sales_workbook(tmp_path / "sales.xlsx")
    columns = _by_name(_profile_workbook(tmp_path, path))
    assert "营业额" in columns["收入"]["business_synonyms"]
    assert "地区" in columns["区域"]["business_synonyms"]


def test_sample_metadata_full_scan(tmp_path: Path) -> None:
    path = write_sales_workbook(tmp_path / "sales.xlsx")
    profiles = _profile_workbook(tmp_path, path)
    sample = profiles[0].sample
    assert sample["strategy"] == "full"
    assert sample["total_rows"] == 8
    assert sample["sampled_rows"] == 8
    assert sample["confidence"] == 1.0
    assert profiles[0].columns[0].profile["sampled"] is False


def test_hybrid_sampling_for_large_table(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["编号", "区域", "收入"])
    for index in range(400):
        worksheet.append([index, f"区域{index % 10}", index * 1.5])
    path = tmp_path / "large.xlsx"
    workbook.save(path)

    profiles = _profile_workbook(
        tmp_path,
        path,
        profile_full_limit=100,
        profile_hybrid_sample=50,
    )
    sample = profiles[0].sample
    assert sample["strategy"] == "hybrid"
    assert sample["total_rows"] == 400
    assert 100 <= sample["sampled_rows"] <= 200
    assert 0 < sample["confidence"] < 1
    assert profiles[0].columns[0].profile["sampled"] is True


def test_enum_values_truncated(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["门店", "收入"])
    for index in range(60):
        for _ in range(2):
            worksheet.append([f"门店{index:02d}", 100])
    path = tmp_path / "enum.xlsx"
    workbook.save(path)

    settings_overrides = {"enum_value_limit": 50}
    profiles = _profile_workbook(tmp_path, path, **settings_overrides)
    column = _by_name(profiles)["门店"]
    assert column["categorical"]["truncated"] is True
    assert len(column["categorical"]["values"]) == 50
    assert column["distinct_count"] == 60


def test_yyyymmdd_numeric_dates(tmp_path: Path) -> None:
    from tests.helpers import write_numeric_dates_workbook

    path = write_numeric_dates_workbook(tmp_path / "dates.xlsx")
    columns = _by_name(_profile_workbook(tmp_path, path))
    temporal = columns["日期"]["temporal"]
    assert temporal["format"] == "YYYYMMDD"
    assert temporal["min"] == "2026-01-01"
    assert temporal["max"] == "2026-01-03"
    assert temporal["period_count"] == 3


def test_excel_serial_dates(tmp_path: Path) -> None:
    path = write_serial_dates_workbook(tmp_path / "serial.xlsx")
    columns = _by_name(_profile_workbook(tmp_path, path))
    temporal = columns["日期"]["temporal"]
    assert temporal["format"] == "excel_serial"
    assert temporal["min"] == "2023-03-15"
    assert temporal["max"] == "2023-03-16"


def test_native_datetime_and_bool(tmp_path: Path) -> None:
    path = write_typed_dates_workbook(tmp_path / "typed.xlsx")
    columns = _by_name(_profile_workbook(tmp_path, path))
    assert columns["日期"]["semantic_type"] == "temporal"
    assert columns["日期"]["temporal"]["format"] == "datetime"
    assert columns["日期"]["temporal"]["granularity"] == "month"
    assert columns["是否促销"]["semantic_type"] == "categorical"
    assert {item["value"] for item in columns["是否促销"]["categorical"]["values"]} == {
        "true",
        "false",
    }


def test_year_column_temporal(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["年份", "收入"])
    for year in (2024, 2025, 2026):
        worksheet.append([year, 100])
    path = tmp_path / "years.xlsx"
    workbook.save(path)

    columns = _by_name(_profile_workbook(tmp_path, path))
    assert columns["年份"]["semantic_type"] == "temporal"
    assert columns["年份"]["temporal"]["format"] == "YYYY"
    assert columns["年份"]["temporal"]["granularity"] == "year"


@pytest.mark.parametrize("column_name", ["备注", "评价"])
def test_high_cardinality_strings_are_text(tmp_path: Path, column_name: str) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append([column_name, "收入"])
    for index in range(300):
        worksheet.append([f"这是一段第{index}行的自由文本内容", 100])
    path = tmp_path / "text.xlsx"
    workbook.save(path)

    columns = _by_name(_profile_workbook(tmp_path, path))
    assert columns[column_name]["semantic_type"] == "text"
