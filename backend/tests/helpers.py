"""测试数据构造工具。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook

SALES_HEADER = ["月份", "区域", "渠道", "产品", "收入", "订单数", "单价", "利润率"]
SALES_ROWS: list[list[Any]] = [
    ["2026-01", "华东", "电商", "产品A", 12500.5, 120, 104.17, 12.5],
    ["2026-01", "华南", "线下", "产品B", 8300.0, 80, 103.75, 10.2],
    ["2026-02", "华东", "电商", "产品A", 9800.0, 95, 103.16, 9.8],
    ["2026-02", "华南", "线下", "产品B", 9100.0, 88, 103.41, 11.1],
    ["2026-03", "华北", "电商", "产品C", 7300.0, 70, 104.29, 8.5],
    ["2026-03", "华东", "线下", "产品A", 11200.0, 108, 103.7, 12.0],
    ["2026-04", "华南", "电商", "产品B", 10100.0, 99, 102.02, 10.9],
    ["2026-04", "华北", "线下", "产品C", 6400.0, 62, 103.23, 7.8],
]


def write_sales_workbook(path: Path, *, title_row: bool = False) -> Path:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "销售明细"
    if title_row:
        worksheet.append(["2026 年华东区销售明细"])
    worksheet.append(SALES_HEADER)
    for row in SALES_ROWS:
        worksheet.append(row)
    workbook.save(path)
    return path


def write_multi_sheet_workbook(path: Path) -> Path:
    workbook = Workbook()
    first = workbook.active
    first.title = "销售明细"
    first.append(SALES_HEADER)
    for row in SALES_ROWS:
        first.append(row)

    second = workbook.create_sheet("日期数据")
    second.append(["日期", "备注"])
    second.append([datetime(2026, 1, 1), "新年活动"])
    second.append([datetime(2026, 1, 2), "日常运营"])

    third = workbook.create_sheet("空表")
    third.append(["列1", "列2"])
    workbook.save(path)
    return path


def write_csv(path: Path, *, encoding: str = "utf-8") -> Path:
    text = (
        "月份,区域,渠道,收入,订单数\n"
        "2026-01,华东,电商,12500.5,120\n"
        "2026-01,华南,线下,8300,80\n"
        "2026-02,华东,电商,9800,95\n"
    )
    path.write_text(text, encoding=encoding)
    return path


def write_numeric_dates_workbook(path: Path) -> Path:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "数字日期"
    worksheet.append(["日期", "区域", "收入"])
    worksheet.append([20260101, "华东", 1000])
    worksheet.append([20260102, "华南", 2000])
    worksheet.append([20260103, "华东", 1500])
    workbook.save(path)
    return path


def write_serial_dates_workbook(path: Path) -> Path:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "序列号日期"
    worksheet.append(["日期", "值"])
    worksheet.append([45000, 1])
    worksheet.append([45001, 2])
    workbook.save(path)
    return path


def write_typed_dates_workbook(path: Path) -> Path:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "原生日期"
    worksheet.append(["日期", "收入", "是否促销"])
    worksheet.append([date(2026, 1, 1), 100, True])
    worksheet.append([date(2026, 2, 1), 200, False])
    workbook.save(path)
    return path


def write_attribution_workbook(path: Path, *, months: int = 12) -> Path:
    """12 个月销售数据，最后一个月华东/电商收入明显下滑（异动归因自检用）。

    每月 4 个「区域 × 渠道」组合，前 11 个月收入稳定：
    华东/电商 10000、华东/线下 6000、华南/电商 8000、华南/线下 5000；
    最后一个月把华东/电商改成 6000（环比 -40%，可稳定触发异动与贡献度分解）。
    """
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "销售明细"
    worksheet.append(["月份", "区域", "渠道", "产品", "收入", "订单数"])
    for month in range(1, months + 1):
        for region, channel, base in (
            ("华东", "电商", 10000),
            ("华东", "线下", 6000),
            ("华南", "电商", 8000),
            ("华南", "线下", 5000),
        ):
            revenue = base
            if month == months and region == "华东" and channel == "电商":
                revenue = 6000
            worksheet.append(
                [
                    f"2026-{month:02d}",
                    region,
                    channel,
                    f"{region}{channel}主打",
                    revenue,
                    max(1, revenue // 100),
                ]
            )
    workbook.save(path)
    return path


def write_large_csv(path: Path, *, rows: int = 30_000) -> Path:
    """生成确定性大 CSV（负载冒烟用；列结构与销售样例一致）。"""
    import random

    regions = ["华东", "华南", "华北", "西南", "东北"]
    channels = ["电商", "线下", "分销"]
    products = [f"产品{index:02d}" for index in range(10)]
    rng = random.Random(42)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write("月份,区域,渠道,产品,收入,订单数\n")
        for index in range(rows):
            handle.write(
                f"2026-{index % 12 + 1:02d},{regions[index % len(regions)]},"
                f"{channels[index % len(channels)]},{products[index % len(products)]},"
                f"{round(rng.uniform(100, 50000), 2)},{rng.randint(1, 500)}\n"
            )
    return path


def write_dirty_workbook(
    path: Path, *, good_first: int = 3, bad_after: int = 3, total: int = 10
) -> Path:
    """构造「样本干净、后续出现脏值」的列，用于验证解析报告的显式告警。

    类型推断只看前 ``good_first`` 行（配合测试把 ``infer_sample_rows`` 调小），
    后续写入时才遇到无法转换的值。
    """
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "脏数据"
    worksheet.append(["区域", "收入"])
    for index in range(total):
        if good_first <= index < good_first + bad_after:
            value: Any = f"不是数字{index}"
        else:
            value = index * 10
        worksheet.append(["华东", value])
    workbook.save(path)
    return path


def write_single_period_workbook(path: Path) -> Path:
    """只有 1 个历史周期的文件：用于验证「无法做时间异动」的降级结论。"""
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "销售明细"
    worksheet.append(SALES_HEADER)
    worksheet.append(["2026-01", "华东", "电商", "产品A", 12500.5, 120, 104.17, 12.5])
    workbook.save(path)
    return path
