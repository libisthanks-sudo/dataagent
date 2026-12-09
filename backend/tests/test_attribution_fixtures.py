"""P3 归因边界固定夹具（架构文档 2.4 / 5.2）。

固定数据来自 ``tests/fixtures/attribution_cases.json``，覆盖：

- 可加性恒等式（同一维度 ΣΔ_i = 维度总变化）；
- 均值 / 比率指标必须提示改用可加口径；
- 负值与上期零基数；
- 不完整周期（各维度总变化不一致）；
- < 2 周期降级为截面分布分析、≥ 8 周期显著性、零基数变化率。

每条用例都是确定性数据，改动算法时必须先让这套夹具全绿。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.domain.insight import InsightServiceImpl
from app.domain.interfaces import ExecutionStepResult

_FIXTURE_FILE = Path(__file__).parent / "fixtures" / "attribution_cases.json"
_CASES: dict[str, Any] = json.loads(_FIXTURE_FILE.read_text(encoding="utf-8"))


def _service() -> InsightServiceImpl:
    return InsightServiceImpl(Settings(database_url="sqlite:///:memory:"))


def _result(rows: list[dict[str, Any]], *, step_type: str) -> ExecutionStepResult:
    return ExecutionStepResult(
        step_id="step_fixture",
        sql="",
        rows=rows,
        row_count=len(rows),
        truncated=False,
        duration_ms=1,
        columns=list(rows[0]) if rows else [],
        status="succeeded",
        step_type=step_type,
    )


def _anomaly_rows(values: list[float]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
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


@pytest.mark.parametrize("case", _CASES["attribute_cases"], ids=lambda case: case["name"])
def test_attribution_fixture_case(case: dict[str, Any]) -> None:
    attribution = _service().attribute(
        _result(case["rows"], step_type="attribute"),
        metric=case["metric"],
        metric_kind=case["metric_kind"],
    )
    expect = case.get("expect", {})

    assert attribution.total_delta == pytest.approx(expect["total_delta"])
    assert attribution.metric_kind == expect.get("metric_kind", case["metric_kind"])

    if expect.get("check_additivity", True):
        # 可加性恒等式：同一维度 ΣΔ_i 必须等于该维度的总变化，贡献度之和
        # 等于总变化 / Σ|Δ_i|
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in attribution.contributors:
            grouped.setdefault(item["dimension"], []).append(item)
        for dimension, expected_total in (expect.get("dimension_totals") or {}).items():
            members = grouped[dimension]
            assert sum(item["delta"] for item in members) == pytest.approx(expected_total)
            gross = sum(abs(item["delta"]) for item in members)
            assert sum(item["contribution"] for item in members) == pytest.approx(
                expected_total / gross
            )

    for fragment in expect.get("notes_containing") or []:
        assert any(fragment in note for note in attribution.notes), (fragment, attribution.notes)
    for fragment in expect.get("forbid_notes_containing") or []:
        assert all(fragment not in note for note in attribution.notes), (
            fragment,
            attribution.notes,
        )
    if "recommended_dimension" in expect:
        assert attribution.recommended_dimension == expect["recommended_dimension"]


@pytest.mark.parametrize("case", _CASES["detect_cases"], ids=lambda case: case["name"])
def test_detection_fixture_case(case: dict[str, Any]) -> None:
    detection = _service().detect(
        _result(_anomaly_rows(case["values"]), step_type="anomaly_detect"),
        period_count=case["period_count"],
    )
    expect = case.get("expect", {})
    assert detection["degraded"] is expect["degraded"]
    for fragment in expect.get("notes_containing") or []:
        assert any(fragment in note for note in detection["notes"]), (fragment, detection["notes"])
    if "conclusion_containing" in expect:
        assert expect["conclusion_containing"] in detection["conclusion"]
    if "latest_is_anomaly" in expect:
        assert (detection["latest"] or {}).get("is_anomaly") is expect["latest_is_anomaly"]
