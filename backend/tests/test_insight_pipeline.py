"""归因/异动全链路：compiler → executor → insight。

现有 ``test_insight.py`` 都是手工构造行，本模块补上真实 SQL 产出，
覆盖 P2 回修的两个核心验收点：

- 高 1：>50 个周期的日粒度异动序列不截断，结论指向真实最新周期，
  且 entity 归因的变化额与异动检测一致；
- 高 5：默认 ``top_k=5`` 时 6 成员维度输出「其他」桶，可加性恒等式成立。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from app.config import Settings
from app.domain.execution import ExecutionServiceImpl
from app.domain.insight import InsightServiceImpl
from app.domain.interfaces import DatasetArtifact, TableArtifact
from tests.execution_helpers import sales_artifact, sales_profile_dict


def _settings() -> Settings:
    return Settings(
        database_url="sqlite:///:memory:",
        anomaly_significance_min_periods=8,
        anomaly_mad_threshold=3.5,
        anomaly_zscore_threshold=2.0,
    )


def _daily_profile() -> dict[str, Any]:
    return {
        "dataset_id": "daily",
        "version": 1,
        "tables": [
            {
                "name": "日数据",
                "internal_name": "table_1",
                "columns": [
                    {
                        "name": "日期",
                        "semantic_type": "temporal",
                        "dtype": "string",
                        "temporal": {
                            "format": "YYYY-MM-DD",
                            "granularity": "day",
                            "min": "2026-01-01",
                            "max": "2026-03-01",
                            "period_count": 60,
                        },
                    },
                    {
                        "name": "区域",
                        "semantic_type": "categorical",
                        "dtype": "string",
                        "categorical": {
                            "values": [
                                {"value": "华东", "count": 60},
                                {"value": "华南", "count": 60},
                            ],
                            "truncated": False,
                            "cardinality": 2,
                        },
                    },
                    {
                        "name": "收入",
                        "semantic_type": "metric",
                        "dtype": "float",
                        "metric": {
                            "metric_kind": "summable",
                            "default_agg": "sum",
                            "unit_guess": "amount",
                        },
                    },
                ],
            }
        ],
    }


def _daily_artifact(path: Path) -> DatasetArtifact:
    return DatasetArtifact(
        dataset_id="daily",
        version=1,
        tables=[
            TableArtifact(
                position=1,
                name="日数据",
                internal_name="table_1",
                parquet_path=path,
                row_count=120,
            )
        ],
    )


def _daily_parquet(path: Path, *, days: int = 60) -> Path:
    start = date(2026, 1, 1)
    connection = duckdb.connect()
    try:
        connection.execute('CREATE TABLE "table_1" (日期 VARCHAR, 区域 VARCHAR, 收入 DOUBLE)')
        rows = []
        for index in range(days):
            day = start + timedelta(days=index)
            value = 5_000.0 if index == days - 1 else 1_000.0
            rows.append((day.isoformat(), "华东", value))
            rows.append((day.isoformat(), "华南", value))
        connection.executemany('INSERT INTO "table_1" VALUES (?, ?, ?)', rows)
        connection.execute(f"COPY \"table_1\" TO '{path}' (FORMAT PARQUET)")
    finally:
        connection.close()
    return path


def test_anomaly_and_attribute_pipeline_agree_on_latest_cycle(tmp_path: Path) -> None:
    """60 天日数据最后一天 5 倍：异动与归因都指向 2026-03-01，变化额一致。"""
    parquet = _daily_parquet(tmp_path / "daily.parquet")
    profile = _daily_profile()
    service = ExecutionServiceImpl(_settings())
    plan = {
        "table": "日数据",
        "intent": "attribution",
        "steps": [
            {
                "id": "step_1",
                "type": "anomaly_detect",
                "metric": "收入",
                "time_column": "日期",
                "granularity": "day",
                "method": "ratio",
                "aggregation": "sum",
            },
            {
                "id": "step_2",
                "type": "attribute",
                "metric": "收入",
                "time_column": "日期",
                "granularity": "day",
                "dimensions": ["区域"],
                "top_k": 5,
                "aggregation": "sum",
            },
        ],
    }
    service.validate(plan, profile)
    results = service.execute(
        service.compile(plan, profile),
        _daily_artifact(parquet),
        step_ids=[step["id"] for step in plan["steps"]],
        step_types=[step["type"] for step in plan["steps"]],
    )
    anomaly_result, attribute_result = results
    assert len(anomaly_result.rows) == 60  # 完整序列，未被 50 行截断
    assert anomaly_result.truncated is False

    insight = InsightServiceImpl(_settings())
    anomaly = insight.detect(anomaly_result, period_count=60, method="ratio")
    attribution = insight.attribute(attribute_result, metric="收入", period_count=60, top_k=5)

    latest = anomaly["latest"]
    assert latest is not None
    assert str(latest["period"]).startswith("2026-03-01")
    assert latest["value"] == pytest.approx(10_000.0)
    assert latest["delta"] == pytest.approx(8_000.0)
    assert latest["change_rate"] == pytest.approx(4.0)
    assert latest["is_anomaly"] is True
    # 同一回答里的异动与归因数字必须一致（QA 复现中的自相矛盾点）
    assert attribution.total_delta == pytest.approx(latest["delta"])
    assert attribution.period_count == 60
    assert attribution.degraded is False


def _six_region_parquet(path: Path) -> Path:
    connection = duckdb.connect()
    try:
        connection.execute('CREATE TABLE "table_1" (月份 VARCHAR, 区域 VARCHAR, 收入 DOUBLE)')
        deltas = {
            "甲区": 100.0,
            "乙区": -60.0,
            "丙区": 40.0,
            "丁区": -30.0,
            "戊区": 20.0,
            "己区": -10.0,
        }
        rows = []
        for region, delta in deltas.items():
            rows.append(("2026-03", region, 1000.0))
            rows.append(("2026-04", region, 1000.0 + delta))
        connection.executemany('INSERT INTO "table_1" VALUES (?, ?, ?)', rows)
        connection.execute(f"COPY \"table_1\" TO '{path}' (FORMAT PARQUET)")
    finally:
        connection.close()
    return path


def test_top_k_pipeline_output_stays_additive(tmp_path: Path) -> None:
    """默认 top_k=5 的 6 成员维度：ΣΔ = dimension_delta，贡献可对账。"""
    parquet = _six_region_parquet(tmp_path / "six_regions.parquet")
    profile = sales_profile_dict()
    service = ExecutionServiceImpl(_settings())
    plan = {
        "table": "销售明细",
        "intent": "attribution",
        "steps": [
            {
                "id": "step_1",
                "type": "attribute",
                "metric": "收入",
                "time_column": "月份",
                "granularity": "month",
                "dimensions": ["区域"],
                "top_k": 5,
                "aggregation": "sum",
            }
        ],
    }
    service.validate(plan, profile)
    result = service.execute(
        service.compile(plan, profile),
        sales_artifact(parquet),
        step_ids=["step_1"],
        step_types=["attribute"],
    )[0]
    attribution = InsightServiceImpl(_settings()).attribute(
        result, metric="收入", period_count=2, top_k=5
    )
    assert attribution.total_delta == pytest.approx(60.0)
    assert attribution.period_count == 2
    deltas = [item["delta"] for item in attribution.contributors]
    assert sum(deltas) == pytest.approx(60.0)
    assert sum(abs(delta) for delta in deltas) == pytest.approx(260.0)
    assert any(item["member"] == "其他" for item in attribution.contributors)
    ranking = attribution.dimension_ranking[0]
    assert ranking["dimension"] == "区域"
    assert ranking["member_count"] == 6  # top 5 + 其他
    assert attribution.recommended_dimension == "区域"
