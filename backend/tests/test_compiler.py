"""计划校验 + 确定性编译器（正确性核心，最高测试密度）。

覆盖：幻觉列名 / 非法枚举 / 指标类型约束 / 时间粒度 / 别名追踪 /
同义词解析 / SQL 确定性，以及全部白名单步骤的执行结果。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.domain.execution import ExecutionServiceImpl
from app.errors import PlanValidationError
from tests.execution_helpers import (
    build_parquet,
    filter_step,
    group_agg_step,
    sales_artifact,
    sales_profile_dict,
)


def _service() -> ExecutionServiceImpl:
    return ExecutionServiceImpl(Settings(database_url="sqlite:///:memory:"))


def _plan(steps: list[dict[str, Any]], *, table: str = "销售明细") -> dict[str, Any]:
    return {"table": table, "intent": "query", "steps": steps}


def _single(step: dict[str, Any], *, table: str = "销售明细") -> dict[str, Any]:
    return _plan([step], table=table)


def _codes(error: PlanValidationError) -> set[str]:
    return {str(item.get("code")) for item in error.errors}


def _compile(steps: list[dict[str, Any]], *, table: str = "销售明细") -> list[str]:
    service = _service()
    plan = _plan(steps, table=table)
    service.validate(plan, sales_profile_dict())
    return service.compile(plan, sales_profile_dict())


# ---------------------------------------------------------------------------
# 幻觉列名 / 非法枚举：必须在编译前拦截
# ---------------------------------------------------------------------------


def test_hallucinated_filter_column_is_rejected() -> None:
    service = _service()
    plan = _single(filter_step(column="城市"))
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "UNKNOWN_COLUMN" in _codes(excinfo.value)
    assert "城市" in excinfo.value.errors[0]["message"]


def test_hallucinated_group_metric_is_rejected() -> None:
    service = _service()
    plan = _single(group_agg_step(column="毛利"))
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "UNKNOWN_COLUMN" in _codes(excinfo.value)


def test_hallucinated_sort_column_is_rejected() -> None:
    service = _service()
    plan = _plan(
        [
            filter_step(),
            group_agg_step(),
            {"id": "step_3", "type": "sort", "column": "不存在的指标"},
        ]
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "UNKNOWN_COLUMN" in _codes(excinfo.value)


def test_illegal_enum_value_is_rejected() -> None:
    service = _service()
    plan = _single(filter_step(column="区域", value="华西"))
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    error = excinfo.value.errors[0]
    assert error["code"] == "INVALID_ENUM"
    assert "华东" in error["message"]
    assert error["allowed_values"]


def test_illegal_enum_in_list_is_rejected() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "filter",
            "condition": {"column": "渠道", "op": "in", "value": ["电商", "直播"]},
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "INVALID_ENUM" in _codes(excinfo.value)


def test_filter_numeric_type_mismatch_is_rejected() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "filter",
            "condition": {"column": "收入", "op": "gt", "value": "很多"},
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "TYPE_MISMATCH" in _codes(excinfo.value)


def test_between_requires_two_values() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "filter",
            "condition": {"column": "收入", "op": "between", "value": [1000]},
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "INVALID_PARAM" in _codes(excinfo.value)


def test_in_requires_non_empty_list() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "filter",
            "condition": {"column": "区域", "op": "in", "value": []},
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "INVALID_PARAM" in _codes(excinfo.value)


# ---------------------------------------------------------------------------
# 指标语义 / 维度 / 时间粒度
# ---------------------------------------------------------------------------


def test_sum_on_ratio_metric_is_rejected() -> None:
    service = _service()
    plan = _single(group_agg_step(column="利润率", function="sum"))
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "METRIC_NOT_ADDITIVE" in _codes(excinfo.value)


def test_avg_on_summable_metric_is_allowed() -> None:
    service = _service()
    plan = _single(group_agg_step(column="收入", function="avg"))
    assert service.compile(plan, sales_profile_dict())


def test_sum_on_non_numeric_column_is_rejected() -> None:
    service = _service()
    plan = _single(group_agg_step(column="区域", function="sum"))
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "TYPE_MISMATCH" in _codes(excinfo.value)


def test_metric_column_as_dimension_is_rejected() -> None:
    service = _service()
    plan = _single(group_agg_step(dimensions=["收入"]))
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "INVALID_DIMENSION" in _codes(excinfo.value)


def test_granularity_finer_than_stored_is_rejected() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "compare_period",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "day",
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "INVALID_GRANULARITY" in _codes(excinfo.value)


def test_compare_period_value_format_is_validated() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "compare_period",
            "metric": "收入",
            "time_column": "月份",
            "current": "2026年4月",
            "previous": "2026-03",
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "INVALID_PERIOD" in _codes(excinfo.value)


def test_attribute_on_ratio_metric_is_rejected() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "attribute",
            "metric": "利润率",
            "time_column": "月份",
            "dimensions": ["渠道"],
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "METRIC_NOT_ADDITIVE" in _codes(excinfo.value)


def test_unknown_table_is_rejected() -> None:
    service = _service()
    plan = _single(filter_step(), table="不存在的表")
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert excinfo.value.details["errors"][0]["code"] == "UNKNOWN_TABLE"


# ---------------------------------------------------------------------------
# 别名解析 / 同义词 / SQL 转义
# ---------------------------------------------------------------------------


def test_business_synonym_resolves_to_real_column() -> None:
    sqls = _compile([group_agg_step(dimensions=["渠道"], column="营业额")])
    # 表达式使用画像中的真实列名；别名保留用户口径（营业额_sum）便于阅读
    assert 'SUM("收入") AS "营业额_sum"' in sqls[0]


def test_sql_injection_like_column_is_rejected() -> None:
    service = _service()
    plan = _single(filter_step(column='月份"; DROP TABLE users; --'))
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "UNKNOWN_COLUMN" in _codes(excinfo.value)


def test_sort_can_reference_aggregate_alias() -> None:
    sqls = _compile(
        [
            filter_step(),
            group_agg_step(),
            {"id": "step_3", "type": "sort", "column": "收入_sum", "direction": "desc"},
        ]
    )
    assert 'ORDER BY "收入_sum" DESC' in sqls[2]


def test_sort_reference_to_upstream_only_alias_fails_before_aggregation() -> None:
    service = _service()
    plan = _plan(
        [
            {"id": "step_1", "type": "sort", "column": "收入_sum"},
            group_agg_step(step_id="step_2"),
        ]
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "UNKNOWN_COLUMN" in _codes(excinfo.value)


def test_compile_is_deterministic() -> None:
    steps = [
        filter_step(),
        group_agg_step(),
        {"id": "step_3", "type": "sort", "column": "收入_sum"},
    ]
    assert _compile(steps) == _compile(steps)


def test_each_step_sql_is_self_contained() -> None:
    sqls = _compile(
        [
            filter_step(),
            group_agg_step(),
            {"id": "step_3", "type": "sort", "column": "收入_sum"},
        ]
    )
    assert sqls[0].count("AS (") == 1
    assert sqls[1].count("AS (") == 2
    assert sqls[2].count("AS (") == 3
    for sql in sqls:
        assert sql.lstrip().startswith("WITH")


# ---------------------------------------------------------------------------
# 全步骤执行
# ---------------------------------------------------------------------------


def test_golden_path_filter_group_sort(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _plan(
        [
            filter_step(),
            group_agg_step(),
            {"id": "step_3", "type": "sort", "column": "收入_sum", "direction": "desc"},
        ]
    )
    service.validate(plan, sales_profile_dict())
    results = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))
    assert [result.status for result in results] == ["succeeded"] * 3
    assert results[-1].rows == [
        {"渠道": "电商", "收入_sum": 10100.0},
        {"渠道": "线下", "收入_sum": 6400.0},
    ]


def test_synonym_dimension_plan_compiles_and_executes(tmp_path: Path) -> None:
    """回归：业务同义词维度（地区→区域）后接同名排序必须可执行，而不是 Binder Error。"""
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _plan(
        [
            {
                "id": "step_1",
                "type": "group_agg",
                "dimensions": ["地区"],
                "metrics": [{"column": "收入", "function": "sum"}],
            },
            {"id": "step_2", "type": "sort", "column": "地区", "direction": "desc"},
        ]
    )
    service.validate(plan, sales_profile_dict())
    results = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))
    assert [result.status for result in results] == ["succeeded", "succeeded"]
    assert results[-1].columns == ["地区", "收入_sum"]
    by_region = {row["地区"]: row["收入_sum"] for row in results[-1].rows}
    assert by_region == {"华东": 33500.5, "华南": 27500.0, "华北": 13700.0}
    # ORDER BY 按字符串（UTF-8）降序，与 DuckDB 的二进制排序一致
    assert [row["地区"] for row in results[-1].rows] == sorted(by_region, reverse=True)


def test_compare_period_values(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "compare_period",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
        }
    )
    service.validate(plan, sales_profile_dict())
    result = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ]
    row = result.rows[0]
    assert row["current_period"] == "2026-04"
    assert row["previous_period"] == "2026-03"
    assert row["current_value"] == pytest.approx(16500.0)
    assert row["previous_value"] == pytest.approx(18500.0)
    assert row["change_rate"] == pytest.approx((16500.0 - 18500.0) / 18500.0, abs=1e-5)


def test_compare_period_with_explicit_periods(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "compare_period",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "current": "2026-02",
            "previous": "2026-01",
        }
    )
    service.validate(plan, sales_profile_dict())
    row = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ].rows[0]
    assert row["current_period"] == "2026-02"
    assert row["previous_period"] == "2026-01"


def test_anomaly_detect_marks_ratio_breaches(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "anomaly_detect",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "threshold": 0.05,
            "method": "ratio",
        }
    )
    service.validate(plan, sales_profile_dict())
    rows = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ].rows
    assert len(rows) == 4
    assert rows[0]["is_anomaly"] is False
    flagged = {row["period"]: row["is_anomaly"] for row in rows}
    assert flagged["2026-02"] is True  # 20800 → 18900，跌幅 9.1%
    assert flagged["2026-04"] is True  # 18500 → 16500，跌幅 10.8%


def test_attribute_contribution_sums_to_signed_total(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "attribute",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "dimensions": ["区域", "渠道"],
            "top_k": 5,
        }
    )
    service.validate(plan, sales_profile_dict())
    rows = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ].rows
    by_dimension: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_dimension.setdefault(row["dimension"], []).append(row)
    assert set(by_dimension) == {"区域", "渠道"}
    for items in by_dimension.values():
        # 带符号贡献度之和 = Δ / Σ|Δ|，其绝对值 ≤ 1；Σ|Δ_i| 恒等于总变化的前提已由 SQL 验证
        assert abs(sum(item["contribution"] for item in items)) <= 1.0
        assert all(abs(item["contribution"]) <= 1.0 for item in items)


def test_drilldown_filter_and_top_k(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "drilldown",
            "dimensions": ["产品"],
            "metric": "收入",
            "filters": [{"column": "区域", "op": "eq", "value": "华东"}],
            "top_k": 2,
        }
    )
    service.validate(plan, sales_profile_dict())
    rows = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ].rows
    assert rows[0]["产品"] == "产品A"
    assert rows[0]["收入_sum"] == pytest.approx(33500.5)
    assert len(rows) <= 2


def test_export_filters_and_columns(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "export",
            "columns": ["月份", "区域", "收入"],
            "filters": [{"column": "收入", "op": "gt", "value": 10000}],
        }
    )
    service.validate(plan, sales_profile_dict())
    result = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ]
    assert result.columns == ["月份", "区域", "收入"]
    assert len(result.rows) == 3
    assert all(row["收入"] > 10000 for row in result.rows)


def test_top_n_without_column_uses_last_column(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _plan(
        [
            group_agg_step(step_id="step_1"),
            {"id": "step_2", "type": "top_n", "n": 1},
        ]
    )
    service.validate(plan, sales_profile_dict())
    rows = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ].rows
    assert rows == [{"渠道": "电商", "收入_sum": 39700.5}]


# ---------------------------------------------------------------------------
# P2：异动显著性 / 贡献度分解维度总量 / 周期不足降级
# ---------------------------------------------------------------------------


def test_anomaly_outputs_significance_columns(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "anomaly_detect",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "method": "ratio",
        }
    )
    service.validate(plan, sales_profile_dict())
    rows = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ].rows
    assert set(rows[0]) >= {"mad_score", "period_count", "is_significant", "zscore"}
    assert all(row["period_count"] == 4 for row in rows)
    # 4 个周期 < 8：不出显著性结论（NULL），只按幅度阈值判断
    assert all(row["is_significant"] is None for row in rows)


def test_anomaly_mad_method_flags_outlier_with_nine_periods(tmp_path: Path) -> None:
    import duckdb

    path = tmp_path / "long.parquet"
    connection = duckdb.connect()
    try:
        connection.execute('CREATE TABLE "table_1" (月份 VARCHAR, 收入 DOUBLE)')
        values = [100.0, 102.0, 99.0, 101.0, 98.0, 103.0, 100.0, 101.0, 500.0]
        connection.executemany(
            'INSERT INTO "table_1" VALUES (?, ?)',
            [(f"2026-{index + 1:02d}", value) for index, value in enumerate(values)],
        )
        connection.execute(f"COPY \"table_1\" TO '{path}' (FORMAT PARQUET)")
    finally:
        connection.close()

    profile = sales_profile_dict()
    for column in profile["tables"][0]["columns"]:
        if column["name"] == "月份":
            column["temporal"] = {**column["temporal"], "period_count": 9}
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "anomaly_detect",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "method": "mad",
        }
    )
    service.validate(plan, profile)
    rows = service.execute(service.compile(plan, profile), sales_artifact(path))[-1].rows
    latest = rows[-1]
    assert latest["period_count"] == 9
    assert latest["is_anomaly"] is True
    assert latest["is_significant"] is True
    assert latest["mad_score"] > 3.5


def test_attribute_outputs_dimension_totals(tmp_path: Path) -> None:
    parquet = build_parquet(tmp_path / "table_1.parquet")
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "attribute",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "dimensions": ["区域", "渠道"],
            "top_k": 5,
        }
    )
    service.validate(plan, sales_profile_dict())
    rows = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(parquet))[
        -1
    ].rows
    by_dimension: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        assert row["dimension_delta"] is not None
        assert row["dimension_gross"] is not None
        by_dimension.setdefault(row["dimension"], []).append(row)
    totals = {dimension: items[0]["dimension_delta"] for dimension, items in by_dimension.items()}
    # 可加性恒等式：各维度成员 Δ 之和 = 该维度总变化（维度间应一致）
    assert totals["区域"] == pytest.approx(totals["渠道"])
    for items in by_dimension.values():
        delta_sum = sum(item["delta"] for item in items)
        assert delta_sum == pytest.approx(items[0]["dimension_delta"])


def test_attribute_top_k_collapses_tail_members_into_other_bucket(tmp_path: Path) -> None:
    """top_k 截断不能丢成员：尾部成员进「其他」桶，保持 ΣΔ_i = dimension_delta。"""
    import duckdb

    path = tmp_path / "six_regions.parquet"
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

    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "attribute",
            "metric": "收入",
            "time_column": "月份",
            "granularity": "month",
            "dimensions": ["区域"],
            "top_k": 5,
        }
    )
    service.validate(plan, sales_profile_dict())
    rows = service.execute(service.compile(plan, sales_profile_dict()), sales_artifact(path))[
        -1
    ].rows
    assert len(rows) == 6  # top 5 + 其他
    members = {row["member"]: row for row in rows}
    assert "其他" in members
    assert members["其他"]["delta"] == pytest.approx(-10.0)
    assert sum(row["delta"] for row in rows) == pytest.approx(60.0)
    assert sum(abs(row["delta"]) for row in rows) == pytest.approx(260.0)
    assert all(row["period_count"] == 2 for row in rows)


def test_validator_rejects_time_filter_that_leaves_one_period() -> None:
    """回归高 3：继承「上月」等时间筛选后只剩一个周期，禁止生成归因。"""
    service = _service()
    plan = _plan(
        [
            filter_step(step_id="step_1", column="月份", value="2026-04"),
            {
                "id": "step_2",
                "type": "attribute",
                "metric": "收入",
                "time_column": "月份",
                "granularity": "month",
                "dimensions": ["区域"],
                "top_k": 5,
            },
        ]
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    codes = _codes(excinfo.value)
    assert "INSUFFICIENT_PERIODS" in codes
    assert "2 个周期" in excinfo.value.errors[0]["message"]


def test_validator_rejects_insufficient_periods() -> None:
    profile = sales_profile_dict()
    for column in profile["tables"][0]["columns"]:
        if column["name"] == "月份":
            column["temporal"] = {**column["temporal"], "period_count": 1}
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "anomaly_detect",
            "metric": "收入",
            "time_column": "月份",
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, profile)
    codes = _codes(excinfo.value)
    assert "INSUFFICIENT_PERIODS" in codes
    assert "截面" in excinfo.value.errors[0]["message"]


def test_zscore_threshold_must_be_std_multiple() -> None:
    service = _service()
    plan = _single(
        {
            "id": "step_1",
            "type": "anomaly_detect",
            "metric": "收入",
            "time_column": "月份",
            "method": "zscore",
            "threshold": 0.05,
        }
    )
    with pytest.raises(PlanValidationError) as excinfo:
        service.validate(plan, sales_profile_dict())
    assert "INVALID_PARAM" in _codes(excinfo.value)
