"""P3 压测冒烟：并发执行无死锁 / 单步超时即降级。

完整规模的 20 并发 × 50 万行压测见 ``scripts/bench_p3.py``；本文件用缩小规模
（10 万行 × 20 并发）在 CI 中持续验证同一执行路径不会死锁或串行化失控。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb

from app.config import Settings
from app.domain.execution import ExecutionServiceImpl
from tests.execution_helpers import sales_artifact, sales_profile_dict

_ROWS = 100_000
_CONCURRENCY = 20


def _large_parquet(path: Path, *, rows: int = _ROWS) -> Path:
    connection = duckdb.connect()
    try:
        connection.execute(
            """
            CREATE TABLE "table_1" AS
            SELECT
              printf('2026-%02d', (i % 12) + 1) AS 月份,
              CASE i % 5
                WHEN 0 THEN '华东' WHEN 1 THEN '华南' WHEN 2 THEN '华北'
                WHEN 3 THEN '西南' ELSE '东北'
              END AS 区域,
              CASE i % 3 WHEN 0 THEN '电商' WHEN 1 THEN '线下' ELSE '分销' END AS 渠道,
              round((i % 997) * 50.25 + 100, 2) AS 收入,
              (i % 500) + 1 AS 订单数
            FROM range(?) AS t(i)
            """,
            [rows],
        )
        connection.execute(f"COPY \"table_1\" TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        connection.close()
    return path


def _plan() -> dict:
    return {
        "table": "销售明细",
        "intent": "query",
        "steps": [
            {
                "id": "step_1",
                "type": "filter",
                "condition": {"column": "月份", "op": "eq", "value": "2026-04"},
            },
            {
                "id": "step_2",
                "type": "group_agg",
                "dimensions": ["渠道"],
                "metrics": [{"column": "收入", "function": "sum"}],
            },
            {"id": "step_3", "type": "sort", "column": "收入_sum", "direction": "desc"},
        ],
    }


def test_concurrent_analysis_has_no_deadlock(tmp_path: Path) -> None:
    parquet = _large_parquet(tmp_path / "large.parquet")
    settings = Settings(
        database_url="sqlite:///:memory:",
        step_timeout_seconds=30,
    )
    service = ExecutionServiceImpl(settings)
    plan = _plan()
    sqls = service.compile(plan, sales_profile_dict())
    artifact = sales_artifact(parquet)
    step_ids = [step["id"] for step in plan["steps"]]
    step_types = [step["type"] for step in plan["steps"]]

    def run() -> tuple[float, list[str]]:
        started = time.perf_counter()
        results = service.execute(sqls, artifact, step_ids=step_ids, step_types=step_types)
        return time.perf_counter() - started, [result.status for result in results]

    with ThreadPoolExecutor(max_workers=_CONCURRENCY) as pool:
        futures = [pool.submit(run) for _ in range(_CONCURRENCY)]
        outcomes = [future.result(timeout=90) for future in futures]

    durations = sorted(duration for duration, _statuses in outcomes)
    assert all(
        statuses == ["succeeded", "succeeded", "succeeded"] for _duration, statuses in outcomes
    )
    p95 = durations[max(0, int(len(durations) * 0.95) - 1)]
    assert p95 < 30, f"分析步骤 P95={p95:.2f}s 超过 30s SLO"
    assert durations[-1] < 60, "并发执行出现异常长尾/疑似死锁"


def test_step_timeout_degrades_without_deadlock(tmp_path: Path) -> None:
    parquet = _large_parquet(tmp_path / "large.parquet", rows=50_000)
    settings = Settings(database_url="sqlite:///:memory:", step_timeout_seconds=0.5)
    service = ExecutionServiceImpl(settings)
    slow_sql = 'SELECT sum(a."收入" + b."收入") FROM "table_1" a CROSS JOIN "table_1" b'

    started = time.perf_counter()
    results = service.execute(
        [slow_sql],
        sales_artifact(parquet),
        step_ids=["slow"],
        step_types=["group_agg"],
    )
    elapsed = time.perf_counter() - started

    assert results[0].status == "timeout"
    assert "超时" in (results[0].error or "")
    assert elapsed < 10, f"超时降级耗时 {elapsed:.2f}s，疑似未中断查询"
