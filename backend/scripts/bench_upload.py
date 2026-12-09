"""上传解析 + 列画像性能基准。

用法::

    python scripts/bench_upload.py --rows 500000 --format xlsx
    python scripts/bench_upload.py --file /path/to/file.xlsx

验收出口（架构文档 5.1 P0）：上传 50MB 文件 < 5s 出画像。
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.domain.ingestion import IngestionServiceImpl  # noqa: E402
from app.domain.interfaces import DatasetSource  # noqa: E402
from app.domain.semantics import SemanticsServiceImpl  # noqa: E402
from app.storage.local import LocalStorage  # noqa: E402

REGIONS = ["华东", "华南", "华北", "西南", "东北"]
CHANNELS = ["电商", "线下", "分销"]
PRODUCTS = [f"产品{i:02d}" for i in range(30)]
HEADERS = [
    "日期",
    "区域",
    "渠道",
    "产品",
    "收入",
    "订单数",
    "单价",
    "利润率",
    "成本",
    "客户数",
    "备注",
]


def generate_xlsx(path: Path, rows: int) -> None:
    from openpyxl import Workbook

    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet("销售明细")
    worksheet.append(HEADERS)
    random.seed(42)
    for index in range(rows):
        month = index % 12 + 1
        revenue = round(random.uniform(100, 50000), 2)
        worksheet.append(
            [
                f"2026-{month:02d}",
                REGIONS[index % len(REGIONS)],
                CHANNELS[index % len(CHANNELS)],
                PRODUCTS[index % len(PRODUCTS)],
                revenue,
                random.randint(1, 500),
                round(revenue / max(1, random.randint(5, 90)), 2),
                round(random.uniform(1, 20), 2),
                round(revenue * random.uniform(0.4, 0.8), 2),
                random.randint(1, 200),
                f"订单备注{index:08d}-客户反馈文本-{random.random():.6f}" * 2,
            ]
        )
    workbook.save(path)


def generate_csv(path: Path, rows: int) -> None:
    random.seed(42)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(",".join(HEADERS) + "\n")
        for index in range(rows):
            month = index % 12 + 1
            revenue = round(random.uniform(100, 50000), 2)
            handle.write(
                f"2026-{month:02d},{REGIONS[index % len(REGIONS)]},"
                f"{CHANNELS[index % len(CHANNELS)]},{PRODUCTS[index % len(PRODUCTS)]},"
                f"{revenue},{random.randint(1, 500)},{round(revenue / 30, 2)},"
                f"{round(random.uniform(1, 20), 2)},{round(revenue * 0.6, 2)},"
                f"{random.randint(1, 200)},订单备注{index:08d}-客户反馈文本\n"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=None, help="已有文件（xlsx/csv）")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--format", choices=["xlsx", "csv"], default="xlsx")
    parser.add_argument(
        "--parser", choices=["auto", "fastexcel", "openpyxl", "calamine"], default="auto"
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 结果")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="dataagent-bench-"))
    if args.file is not None:
        source_path = args.file
        file_type = source_path.suffix.lstrip(".").lower()
    else:
        source_path = workdir / f"bench.{args.format}"
        generate = generate_xlsx if args.format == "xlsx" else generate_csv
        started = time.perf_counter()
        generate(source_path, args.rows)
        print(
            f"生成 {args.rows} 行文件耗时 {time.perf_counter() - started:.1f}s，"
            f"大小 {source_path.stat().st_size / 1024 / 1024:.1f}MB"
        )
        file_type = args.format

    settings = Settings(
        storage_dir=workdir / "storage",
        xlsx_parser=args.parser,
        env="test",
        auto_create_tables=False,
    )
    storage = LocalStorage(settings.storage_dir)
    semantics = SemanticsServiceImpl(settings)
    ingestion = IngestionServiceImpl(storage, semantics, settings)

    from io import BytesIO

    stored = storage.save_upload(
        BytesIO(source_path.read_bytes()), suffix=f".{file_type}", max_bytes=200 * 1024 * 1024
    )
    started = time.perf_counter()
    result = ingestion.build_dataset(
        DatasetSource(
            owner_id="bench",
            name="bench",
            original_filename=source_path.name,
            file_type=file_type,
            upload_path=stored.path,
        )
    )
    elapsed = time.perf_counter() - started

    size_mb = source_path.stat().st_size / 1024 / 1024
    column_count = sum(len(table.columns) for table in result.dataset.tables)
    payload = {
        "file": str(source_path),
        "size_mb": round(size_mb, 2),
        "rows": result.parse_report.get("total_rows"),
        "tables": len(result.dataset.tables),
        "columns": column_count,
        "parser": result.parse_report.get("parser"),
        "elapsed_seconds": round(elapsed, 3),
        "slo_5s": elapsed < 5.0,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(
            f"文件 {payload['size_mb']}MB / {payload['rows']} 行 / {payload['tables']} 表 / "
            f"{payload['columns']} 列，解析+画像 {payload['elapsed_seconds']}s "
            f"（{payload['parser']}），SLO<5s：{'PASS' if payload['slo_5s'] else 'FAIL'}"
        )
    return 0 if payload["slo_5s"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
