"""画像正确率抽检夹具（验收：正确率 ≥ 95%）。

用一张接近真实业务的宽表，对 semantic_type、metric_kind、
时间格式与粒度逐项断言，并计算整体正确率。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from openpyxl import Workbook

from app.domain.ingestion import IngestionServiceImpl
from app.domain.interfaces import DatasetSource
from app.domain.semantics import SemanticsServiceImpl
from app.storage.local import LocalStorage
from tests.conftest import build_settings

# 列名 → (semantic_type, temporal.format, temporal.granularity / metric.metric_kind)
EXPECTED: dict[str, tuple[str, str | None, str | None]] = {
    "月份": ("temporal", "YYYY-MM", "month"),
    "日期": ("temporal", "datetime", "day"),
    "订单日期": ("temporal", "YYYYMMDD", "day"),
    "年份": ("temporal", "YYYY", "year"),
    "区域": ("categorical", None, None),
    "渠道": ("categorical", None, None),
    "产品": ("categorical", None, None),
    "状态": ("categorical", None, None),
    "城市": ("categorical", None, None),
    "是否促销": ("categorical", None, None),
    "收入": ("metric", None, "summable"),
    "成本": ("metric", None, "summable"),
    "订单数": ("metric", None, "summable"),
    "客户数": ("metric", None, "summable"),
    "单价": ("metric", None, "avg"),
    "评分": ("metric", None, "avg"),
    "利润率": ("metric", None, "ratio"),
    "订单号": ("id", None, None),
    "客户ID": ("id", None, None),
    "备注": ("text", None, None),
}


def _build_fixture(path: Path, rows: int = 60) -> Path:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "业务宽表"
    headers = list(EXPECTED.keys())
    worksheet.append(headers)
    start = date(2026, 1, 1)
    regions = ["华东", "华南", "华北"]
    channels = ["电商", "线下", "分销"]
    products = ["产品A", "产品B", "产品C"]
    statuses = ["已完成", "进行中", "已取消"]
    cities = ["上海", "深圳", "北京"]
    for index in range(rows):
        day = start + timedelta(days=index)
        revenue = 1000 + index * 37.5
        worksheet.append(
            [
                f"{day.year:04d}-{day.month:02d}",
                day,
                int(day.strftime("%Y%m%d")),
                2024 + index % 3,
                regions[index % 3],
                channels[index % 3],
                products[index % 3],
                statuses[index % 3],
                cities[index % 3],
                index % 2 == 0,
                round(revenue, 2),
                round(revenue * 0.6, 2),
                10 + index % 7,
                3 + index % 5,
                round(revenue / (10 + index % 7), 2),
                1 + index % 5,
                round(0.05 + (index % 10) * 0.01, 4),
                f"SO{index:08d}",
                f"C{index:06d}",
                f"第{index}行客户的自由文本反馈，描述售后体验与产品建议。",
            ]
        )
    workbook.save(path)
    return path


def test_profile_accuracy_at_least_95_percent(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    storage = LocalStorage(settings.storage_dir)
    semantics = SemanticsServiceImpl(settings)
    ingestion = IngestionServiceImpl(storage, semantics, settings)

    path = _build_fixture(tmp_path / "accuracy.xlsx")
    stored = storage.save_upload(path.open("rb"), suffix=".xlsx", max_bytes=10 * 1024 * 1024)
    result = ingestion.build_dataset(
        DatasetSource(
            owner_id="u1",
            name="accuracy",
            original_filename=path.name,
            file_type="xlsx",
            upload_path=stored.path,
        )
    )
    columns = {column.column_name: column.profile for column in result.profiles[0].columns}

    checks: list[tuple[str, str, bool]] = []
    for name, (semantic_type, temporal_format, extra) in EXPECTED.items():
        profile = columns.get(name)
        assert profile is not None, f"缺少列画像：{name}"
        checks.append((name, "semantic_type", profile["semantic_type"] == semantic_type))
        if temporal_format is not None:
            actual_format = profile.get("temporal", {}).get("format")
            checks.append((name, "temporal.format", actual_format == temporal_format))
            actual_granularity = profile.get("temporal", {}).get("granularity")
            checks.append((name, "temporal.granularity", actual_granularity == extra))
        if semantic_type == "metric":
            actual_kind = profile.get("metric", {}).get("metric_kind")
            checks.append((name, "metric.metric_kind", actual_kind == extra))

    passed = sum(1 for _, _, ok in checks if ok)
    accuracy = passed / len(checks)
    mismatches = [f"{name}:{field}" for name, field, ok in checks if not ok]
    assert accuracy >= 0.95, f"画像正确率 {accuracy:.2%} 低于 95%，未命中：{mismatches}"
