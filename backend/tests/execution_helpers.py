"""执行层测试夹具：销售样例的列画像与 Parquet 快照。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb

from app.domain.interfaces import DatasetArtifact, TableArtifact

SALES_PROFILE_COLUMNS: list[dict[str, Any]] = [
    {
        "name": "月份",
        "semantic_type": "temporal",
        "dtype": "string",
        "temporal": {
            "format": "YYYY-MM",
            "granularity": "month",
            "min": "2026-01",
            "max": "2026-04",
            "period_count": 4,
        },
    },
    {
        "name": "区域",
        "semantic_type": "categorical",
        "dtype": "string",
        "categorical": {
            "values": [
                {"value": "华东", "count": 3},
                {"value": "华南", "count": 3},
                {"value": "华北", "count": 2},
            ],
            "truncated": False,
            "cardinality": 3,
        },
        "business_synonyms": ["地区", "大区", "region"],
    },
    {
        "name": "渠道",
        "semantic_type": "categorical",
        "dtype": "string",
        "categorical": {
            "values": [{"value": "电商", "count": 4}, {"value": "线下", "count": 4}],
            "truncated": False,
            "cardinality": 2,
        },
        "business_synonyms": ["销售渠道", "channel"],
    },
    {
        "name": "产品",
        "semantic_type": "categorical",
        "dtype": "string",
        "categorical": {
            "values": [
                {"value": "产品A", "count": 3},
                {"value": "产品B", "count": 3},
                {"value": "产品C", "count": 2},
            ],
            "truncated": False,
            "cardinality": 3,
        },
    },
    {
        "name": "收入",
        "semantic_type": "metric",
        "dtype": "float",
        "metric": {"metric_kind": "summable", "default_agg": "sum", "unit_guess": "amount"},
        "business_synonyms": ["营业额", "销售额", "营收", "revenue", "sales"],
    },
    {
        "name": "订单数",
        "semantic_type": "metric",
        "dtype": "int",
        "metric": {"metric_kind": "summable", "default_agg": "sum", "unit_guess": "count"},
    },
    {
        "name": "单价",
        "semantic_type": "metric",
        "dtype": "float",
        "metric": {"metric_kind": "avg", "default_agg": "avg", "unit_guess": "amount"},
    },
    {
        "name": "利润率",
        "semantic_type": "metric",
        "dtype": "float",
        "metric": {"metric_kind": "ratio", "default_agg": "avg", "unit_guess": "percentage"},
    },
]


def sales_profile_dict() -> dict[str, Any]:
    return {
        "dataset_id": "dataset-1",
        "version": 1,
        "tables": [
            {
                "name": "销售明细",
                "internal_name": "table_1",
                "columns": [dict(column) for column in SALES_PROFILE_COLUMNS],
            }
        ],
    }


SALES_ROWS = [
    ("2026-01", "华东", "电商", "产品A", 12500.5, 120, 104.17, 12.5),
    ("2026-01", "华南", "线下", "产品B", 8300.0, 80, 103.75, 10.2),
    ("2026-02", "华东", "电商", "产品A", 9800.0, 95, 103.16, 9.8),
    ("2026-02", "华南", "线下", "产品B", 9100.0, 88, 103.41, 11.1),
    ("2026-03", "华北", "电商", "产品C", 7300.0, 70, 104.29, 8.5),
    ("2026-03", "华东", "线下", "产品A", 11200.0, 108, 103.7, 12.0),
    ("2026-04", "华南", "电商", "产品B", 10100.0, 99, 102.02, 10.9),
    ("2026-04", "华北", "线下", "产品C", 6400.0, 62, 103.23, 7.8),
]


def build_parquet(path: Path, *, table: str = "table_1") -> Path:
    connection = duckdb.connect()
    try:
        connection.execute(
            f'CREATE TABLE "{table}" ('
            "月份 VARCHAR, 区域 VARCHAR, 渠道 VARCHAR, 产品 VARCHAR, "
            "收入 DOUBLE, 订单数 BIGINT, 单价 DOUBLE, 利润率 DOUBLE)"
        )
        connection.executemany(f'INSERT INTO "{table}" VALUES (?, ?, ?, ?, ?, ?, ?, ?)', SALES_ROWS)
        connection.execute(f"COPY \"{table}\" TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        connection.close()
    return path


def sales_artifact(parquet_path: Path) -> DatasetArtifact:
    return DatasetArtifact(
        dataset_id="dataset-1",
        version=1,
        tables=[
            TableArtifact(
                position=1,
                name="销售明细",
                internal_name="table_1",
                parquet_path=parquet_path,
                row_count=len(SALES_ROWS),
            )
        ],
    )


def filter_step(step_id: str = "step_1", column: str = "月份", value: str = "2026-04") -> dict:
    return {
        "id": step_id,
        "type": "filter",
        "condition": {"column": column, "op": "eq", "value": value},
    }


def group_agg_step(
    step_id: str = "step_2",
    dimensions: list[str] | None = None,
    column: str = "收入",
    function: str = "sum",
) -> dict:
    return {
        "id": step_id,
        "type": "group_agg",
        "dimensions": dimensions if dimensions is not None else ["渠道"],
        "metrics": [{"column": column, "function": function}],
    }


__all__ = [
    "SALES_PROFILE_COLUMNS",
    "SALES_ROWS",
    "build_parquet",
    "filter_step",
    "group_agg_step",
    "sales_artifact",
    "sales_profile_dict",
]
