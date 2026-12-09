"""洞察引擎固定夹具（架构文档 2.4 边界用例）。

覆盖：可加性恒等式、负值/零基数、不完整周期、< 2 周期降级、
≥ 8 周期的 z-score / 稳健 MAD 显著性、维度重要性排序与下钻建议。
"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.domain.insight import InsightServiceImpl
from app.domain.insight.statistics import (
    median,
    median_absolute_deviation,
    robust_zscore,
    zscore,
)
from app.domain.interfaces import ExecutionStepResult


def _service() -> InsightServiceImpl:
    return InsightServiceImpl(
        Settings(
            database_url="sqlite:///:memory:",
            anomaly_significance_min_periods=8,
            anomaly_mad_threshold=3.5,
            anomaly_zscore_threshold=2.0,
        )
    )


def _result(rows: list[dict], *, step_type: str = "attribute") -> ExecutionStepResult:
    return ExecutionStepResult(
        step_id="step_1",
        sql="",
        rows=rows,
        row_count=len(rows),
        truncated=False,
        duration_ms=1,
        columns=list(rows[0]) if rows else [],
        status="succeeded",
        step_type=step_type,
    )


def _anomaly_rows(values: list[float]) -> list[dict]:
    rows: list[dict] = []
    for index, value in enumerate(values):
        previous = values[index - 1] if index > 0 else None
        delta = None if previous is None else value - previous
        rate = None if not previous else delta / abs(previous)
        rows.append(
            {
                "period": f"2026-{index + 1:02d}",
                "value": value,
                "previous_value": previous,
                "delta": delta,
                "change_rate": rate,
                "period_count": len(values),
                "is_anomaly": bool(rate is not None and abs(rate) >= 0.05),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 统计工具
# ---------------------------------------------------------------------------


def test_median_and_mad_are_robust_to_outliers() -> None:
    values = [100, 101, 102, 103, 104, 105, 106, 107, 500]
    assert median(values) == 104
    mad = median_absolute_deviation(values)
    assert mad == 2
    assert robust_zscore(500, values) is not None
    assert robust_zscore(500, values) > 3.5
    assert zscore(500, values) > 2.5


def test_degenerate_series_has_no_significance_score() -> None:
    values = [100, 100, 100, 100, 100, 100, 100, 100]
    assert median_absolute_deviation(values) == 0
    assert robust_zscore(200, values) is None


# ---------------------------------------------------------------------------
# 异动检测
# ---------------------------------------------------------------------------


def test_detect_marks_significance_with_eight_periods() -> None:
    rows = _anomaly_rows([100, 102, 99, 101, 98, 103, 100, 101, 500])
    detection = _service().detect(_result(rows, step_type="anomaly_detect"), period_count=9)
    assert detection["degraded"] is False
    assert detection["period_count"] == 9
    assert detection["latest"]["is_anomaly"] is True
    assert any("显著性" in note and "显著异动" in note for note in detection["notes"])
    assert "判定为异动" in detection["conclusion"]


def test_detect_under_eight_periods_reports_magnitude_only() -> None:
    rows = _anomaly_rows([100, 120, 90, 300])
    detection = _service().detect(_result(rows, step_type="anomaly_detect"), period_count=4)
    assert detection["degraded"] is False
    assert any("不做显著性判定" in note for note in detection["notes"])
    assert "未做显著性判定" in detection["conclusion"]


def test_detect_less_than_two_periods_degrades_to_cross_section() -> None:
    rows = _anomaly_rows([100])
    detection = _service().detect(_result(rows, step_type="anomaly_detect"), period_count=1)
    assert detection["degraded"] is True
    assert detection["latest"] is None
    assert any("缺少历史周期" in note for note in detection["notes"])
    assert "截面" in detection["conclusion"]


def test_detect_zero_base_notes_undefined_change_rate() -> None:
    rows = _anomaly_rows([0, 50, 60, 70, 80, 90, 100, 110])
    detection = _service().detect(_result(rows, step_type="anomaly_detect"), period_count=8)
    assert detection["degraded"] is False
    assert any("基数为 0" in note for note in detection["notes"])


def test_detect_picks_latest_period_by_value_not_row_order() -> None:
    """回归高 1：最新周期按 period 值取，不能依赖数组末行（展示层可能重排）。"""
    rows = _anomaly_rows([100, 120, 80, 500])
    rows.reverse()  # 最新周期 2026-04=500 被放到最前面
    detection = _service().detect(_result(rows, step_type="anomaly_detect"), period_count=4)
    assert detection["latest"]["period"] == "2026-04"
    assert detection["latest"]["value"] == 500
    assert detection["latest"]["is_anomaly"] is True


def test_attribute_degrades_when_filtered_period_count_is_one() -> None:
    """回归高 3：筛选后只剩 1 个周期时不得把整期值当变化贡献。"""
    rows = [
        {
            "dimension": "区域",
            "member": "华东",
            "current_value": 605476.95,
            "previous_value": 0,
            "delta": 605476.95,
            "contribution": 1.0,
            "dimension_delta": 605476.95,
            "dimension_gross": 605476.95,
            "period_count": 1,
        },
        {
            "dimension": "区域",
            "member": "华南",
            "current_value": 0,
            "previous_value": 0,
            "delta": 0,
            "contribution": 0,
            "dimension_delta": 605476.95,
            "dimension_gross": 605476.95,
            "period_count": 1,
        },
    ]
    attribution = _service().attribute(_result(rows), metric="收入", period_count=1)
    assert attribution.degraded is True
    assert attribution.period_count == 1
    assert attribution.total_delta == 0
    assert attribution.dimension_ranking == []
    assert attribution.recommended_dimension is None
    assert any("无法构成时间对比" in note for note in attribution.notes)


# ---------------------------------------------------------------------------
# 贡献度分解
# ---------------------------------------------------------------------------


def _attribute_rows() -> list[dict]:
    return [
        # 区域维度：Δ = 10 − 4 + 2 = 8；Σ|Δ| = 16
        {
            "dimension": "区域",
            "member": "华东",
            "current_value": 60,
            "previous_value": 50,
            "delta": 10,
            "contribution": 0.625,
            "dimension_delta": 8,
            "dimension_gross": 16,
        },
        {
            "dimension": "区域",
            "member": "华南",
            "current_value": 30,
            "previous_value": 34,
            "delta": -4,
            "contribution": -0.25,
            "dimension_delta": 8,
            "dimension_gross": 16,
        },
        {
            "dimension": "区域",
            "member": "华北",
            "current_value": 20,
            "previous_value": 18,
            "delta": 2,
            "contribution": 0.125,
            "dimension_delta": 8,
            "dimension_gross": 16,
        },
        # 渠道维度：Δ = 6 + 2 = 8；Σ|Δ| = 8（集中度更高）
        {
            "dimension": "渠道",
            "member": "电商",
            "current_value": 80,
            "previous_value": 74,
            "delta": 6,
            "contribution": 0.75,
            "dimension_delta": 8,
            "dimension_gross": 8,
        },
        {
            "dimension": "渠道",
            "member": "线下",
            "current_value": 30,
            "previous_value": 28,
            "delta": 2,
            "contribution": 0.25,
            "dimension_delta": 8,
            "dimension_gross": 8,
        },
    ]


def test_attribute_satisfies_additivity_identity() -> None:
    attribution = _service().attribute(_result(_attribute_rows()), metric="收入")
    grouped: dict[str, list[dict]] = {}
    for item in attribution.contributors:
        grouped.setdefault(item["dimension"], []).append(item)
    for items in grouped.values():
        assert sum(item["delta"] for item in items) == pytest.approx(8)
        gross = sum(abs(item["delta"]) for item in items)
        assert sum(item["contribution"] for item in items) == pytest.approx(8 / gross)
    assert attribution.total_delta == pytest.approx(8)


def test_attribute_dimension_ranking_prefers_concentrated_dimension() -> None:
    attribution = _service().attribute(_result(_attribute_rows()), metric="收入")
    ranking = attribution.dimension_ranking
    assert [item["dimension"] for item in ranking] == ["渠道", "区域"]
    assert ranking[0]["importance"] == pytest.approx(0.75)
    assert ranking[0]["top_member"] == "电商"
    assert attribution.recommended_dimension == "渠道"
    assert _service().suggest_drilldown(attribution) == ["渠道", "区域"]


def test_attribute_handles_negative_values_and_zero_base() -> None:
    rows = [
        {
            "dimension": "产品",
            "member": "新产品",
            "current_value": 200,
            "previous_value": 0,
            "delta": 200,
            "contribution": 1.0,
            "dimension_delta": 150,
            "dimension_gross": 200,
        },
        {
            "dimension": "产品",
            "member": "老产品",
            "current_value": 700,
            "previous_value": 750,
            "delta": -50,
            "contribution": -0.25,
            "dimension_delta": 150,
            "dimension_gross": 200,
        },
    ]
    attribution = _service().attribute(_result(rows), metric="收入")
    assert any("上期基数为 0" in note for note in attribution.notes)
    assert attribution.contributors[0]["member"] == "新产品"
    assert attribution.contributors[0]["contribution"] == pytest.approx(1.0)
    assert attribution.contributors[1]["contribution"] == pytest.approx(-0.25)


def test_attribute_flags_incomplete_periods() -> None:
    rows = _attribute_rows()
    rows[0]["dimension_delta"] = 12  # 区域总变化与渠道不一致
    attribution = _service().attribute(_result(rows), metric="收入")
    assert any("各维度总变化不一致" in note for note in attribution.notes)


def test_attribute_ratio_metric_has_additivity_warning() -> None:
    attribution = _service().attribute(
        _result(_attribute_rows()), metric="利润率", metric_kind="ratio"
    )
    assert any("不满足可加性" in note for note in attribution.notes)
    assert attribution.metric_kind == "ratio"


def test_attribute_empty_result_is_explicit() -> None:
    attribution = _service().attribute(_result([], step_type="attribute"), metric="收入")
    assert attribution.total_delta == 0
    assert attribution.contributors == []
    assert attribution.recommended_dimension is None
    assert any("结果为空" in note for note in attribution.notes)
