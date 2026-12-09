"""DuckDB 执行器：结果规整、截断、失败/超时降级。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb

from app.config import Settings
from app.domain.execution import ExecutionServiceImpl
from app.domain.interfaces import DatasetArtifact, TableArtifact


def _artifact(parquet: Path, *, row_count: int = 1) -> DatasetArtifact:
    return DatasetArtifact(
        dataset_id="d1",
        version=1,
        tables=[
            TableArtifact(
                position=1,
                name="宽表",
                internal_name="table_1",
                parquet_path=parquet,
                row_count=row_count,
            )
        ],
    )


def _wide_parquet(path: Path, *, rows: int = 60, columns: int = 12) -> Path:
    connection = duckdb.connect()
    try:
        definitions = ", ".join(f'"c{index}" DOUBLE' for index in range(columns))
        connection.execute(f'CREATE TABLE "table_1" (id INTEGER, {definitions})')
        segment = ", ".join("?" for _ in range(columns + 1))
        data = [[row, *[row + index / 1000 for index in range(columns)]] for row in range(rows)]
        connection.executemany(f'INSERT INTO "table_1" VALUES ({segment})', data)
        connection.execute(f"COPY \"table_1\" TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        connection.close()
    return path


def test_rows_and_columns_are_truncated(tmp_path: Path) -> None:
    parquet = _wide_parquet(tmp_path / "wide.parquet", rows=60, columns=12)
    settings = Settings(
        database_url="sqlite:///:memory:", result_max_rows=50, result_max_columns=10
    )
    service = ExecutionServiceImpl(settings)
    sql = 'SELECT * FROM "table_1"'
    result = service.execute([sql], _artifact(parquet, row_count=60))[0]
    assert result.status == "succeeded"
    assert len(result.rows) == 50
    assert len(result.columns) == 10
    assert result.truncated is True
    # 展示行与真实行数分离：row_count/total_rows 是截断前的真实总数
    assert result.row_count == 60
    assert result.total_rows == 60
    assert len(result.rows) == 50


def test_values_are_normalized(tmp_path: Path) -> None:
    parquet = tmp_path / "values.parquet"
    connection = duckdb.connect()
    try:
        connection.execute(
            'CREATE TABLE "table_1" (d DATE, t TIMESTAMP, v DOUBLE, b BOOLEAN, s VARCHAR)'
        )
        connection.execute(
            'INSERT INTO "table_1" VALUES '
            "(DATE '2026-01-02', TIMESTAMP '2026-01-02 03:04:05', 0.123456789, TRUE, '华东')"
        )
        connection.execute(f"COPY \"table_1\" TO '{parquet}' (FORMAT PARQUET)")
    finally:
        connection.close()
    service = ExecutionServiceImpl(Settings(database_url="sqlite:///:memory:"))
    row = service.execute(['SELECT * FROM "table_1"'], _artifact(parquet))[0].rows[0]
    assert row["d"] == "2026-01-02"
    assert row["t"] == "2026-01-02 03:04:05"
    assert row["v"] == 0.123457  # 保留 6 位小数
    assert row["b"] is True
    assert row["s"] == "华东"


def test_failed_step_marks_following_skipped(tmp_path: Path) -> None:
    parquet = _wide_parquet(tmp_path / "wide.parquet")
    service = ExecutionServiceImpl(Settings(database_url="sqlite:///:memory:"))
    results = service.execute(
        ['SELECT * FROM "missing_table"', 'SELECT * FROM "table_1"'],
        _artifact(parquet),
        step_ids=["step_1", "step_2"],
        step_types=["filter", "group_agg"],
    )
    assert results[0].status == "failed"
    assert results[0].error
    assert results[1].status == "skipped"
    assert results[1].step_type == "group_agg"


def test_step_timeout_interrupts_query(tmp_path: Path) -> None:
    parquet = _wide_parquet(tmp_path / "wide.parquet")
    service = ExecutionServiceImpl(
        Settings(database_url="sqlite:///:memory:", step_timeout_seconds=0.2)
    )
    results = service.execute(
        ["SELECT count(*) FROM range(1000000000000) r1, range(1000) r2"],
        _artifact(parquet),
        step_ids=["slow"],
    )
    assert results[0].status == "timeout"
    assert "超时" in (results[0].error or "")


def test_callbacks_fire_for_each_step(tmp_path: Path) -> None:
    parquet = _wide_parquet(tmp_path / "wide.parquet")
    service = ExecutionServiceImpl(Settings(database_url="sqlite:///:memory:"))
    started: list[tuple[int, str]] = []
    done: list[str] = []
    service.execute(
        ['SELECT * FROM "table_1" LIMIT 1', 'SELECT * FROM "table_1" LIMIT 2'],
        _artifact(parquet),
        step_ids=["s1", "s2"],
        on_step_start=lambda index, step_id: started.append((index, step_id)),
        on_step_done=lambda result: done.append(result.step_id),
    )
    assert started == [(0, "s1"), (1, "s2")]
    assert done == ["s1", "s2"]


def _series_parquet(path: Path, *, days: int = 60, last_value: float = 10_000.0) -> Path:
    start = date(2026, 1, 1)
    connection = duckdb.connect()
    try:
        connection.execute('CREATE TABLE "table_1" (period VARCHAR, value DOUBLE)')
        rows = []
        for index in range(days):
            value = last_value if index == days - 1 else 2_000.0
            rows.append(((start + timedelta(days=index)).isoformat(), value))
        connection.executemany('INSERT INTO "table_1" VALUES (?, ?)', rows)
        connection.execute(f"COPY \"table_1\" TO '{path}' (FORMAT PARQUET)")
    finally:
        connection.close()
    return path


def test_anomaly_series_is_not_truncated_beyond_display_limit(tmp_path: Path) -> None:
    """>50 周期的异动序列必须完整返回：截断会丢掉真实最新周期。"""
    parquet = _series_parquet(tmp_path / "daily.parquet")
    service = ExecutionServiceImpl(Settings(database_url="sqlite:///:memory:", result_max_rows=50))
    sql = 'SELECT period, value FROM "table_1" ORDER BY period'
    result = service.execute(
        [sql], _artifact(parquet, row_count=60), step_types=["anomaly_detect"]
    )[0]
    assert result.status == "succeeded"
    assert len(result.rows) == 60  # 不被 50 行展示上限截断
    assert result.truncated is False
    assert result.row_count == 60
    assert result.rows[-1]["value"] == 10_000.0


def test_truncated_group_agg_reports_true_total_and_sql_aggregate(tmp_path: Path) -> None:
    """截断只影响展示行：row_count 是真实组数，aggregates 是全量 SQL 合计。"""
    parquet = tmp_path / "groups.parquet"
    connection = duckdb.connect()
    try:
        connection.execute('CREATE TABLE "table_1" (grp VARCHAR, value DOUBLE)')
        connection.executemany(
            'INSERT INTO "table_1" VALUES (?, ?)',
            [(f"组{index:03d}", 10.0) for index in range(144)],
        )
        connection.execute(f"COPY \"table_1\" TO '{parquet}' (FORMAT PARQUET)")
    finally:
        connection.close()
    service = ExecutionServiceImpl(Settings(database_url="sqlite:///:memory:", result_max_rows=50))
    sql = 'SELECT grp, value FROM "table_1" ORDER BY value DESC'
    result = service.execute([sql], _artifact(parquet, row_count=144), step_types=["group_agg"])[0]
    assert len(result.rows) == 50  # 展示行
    assert result.row_count == 144  # 真实组数
    assert result.total_rows == 144
    assert result.truncated is True
    assert result.aggregates["value"] == 1_440.0  # 全量合计，不是前 50 行之和


def test_export_step_keeps_full_detail_beyond_display_limit(tmp_path: Path) -> None:
    parquet = _wide_parquet(tmp_path / "wide.parquet", rows=120, columns=12)
    settings = Settings(
        database_url="sqlite:///:memory:",
        result_max_rows=50,
        result_max_columns=10,
        export_max_rows=100,
    )
    service = ExecutionServiceImpl(settings)
    sql = 'SELECT * FROM "table_1" LIMIT 100'

    export = service.execute([sql], _artifact(parquet, row_count=120), step_types=["export"])[0]
    assert len(export.rows) == 100  # S2 取数不受展示层 50 行限制
    assert len(export.columns) == 13  # 也不受 10 列限制
    assert export.truncated is False

    display = service.execute([sql], _artifact(parquet, row_count=120), step_types=["group_agg"])[0]
    assert len(display.rows) == 50
    assert len(display.columns) == 10
    assert display.truncated is True
