"""Insight 洞察引擎（P2 锚点算法，架构文档 2.4）。

职责边界：本模块是**纯计算**层——输入执行器的聚合结果（已经过行/列截断的
中间结果），输出结论文本所需的指标、贡献度排名与下钻建议。它不访问数据库、
不依赖其他领域模块的实现（模块边界见架构文档 2.11）。

正确性约束：

- 贡献度分解只对可加指标（summable / count）成立；均值/比率类指标必须在
  语义层转为分子分母或提示改用可加口径（校验器已拦截 ``sum`` 的非法使用）。
- ``带符号贡献度 = Δ_i / Σ|Δ_i|``；维度重要性 = 该维度 top 成员的 ``|Δ_i|``
  占该维度 ``Σ|Δ_i|`` 的集中度，跨维度排序选出最值得下钻的维度。
- 周期数 < 2 时时间异动不成立，明确降级为截面分布分析。
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

from app.config import Settings
from app.domain.insight.statistics import finite_values, robust_zscore, to_float, zscore
from app.domain.interfaces import AttributionResult, ExecutionStepResult, InsightService

_MISSING_PERIODS_NOTE = "该文件缺少历史周期，无法做时间异动，以下为截面分布分析"


class InsightServiceImpl(InsightService):
    """异动检测、贡献度分解与下钻维度推荐。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ------------------------------------------------------------------
    # 异动检测
    # ------------------------------------------------------------------
    def detect(
        self,
        result: ExecutionStepResult,
        *,
        period_count: int = 0,
        method: str = "ratio",
        threshold: float | None = None,
        min_periods: int | None = None,
    ) -> dict[str, Any]:
        """在 ``anomaly_detect`` 结果上给出「幅度 + 显著性」双重结论。"""
        rows = [row for row in result.rows if isinstance(row, Mapping)]
        minimum = (
            self.settings.anomaly_significance_min_periods if min_periods is None else min_periods
        )
        effective_method = method or "ratio"
        effective_threshold = self._resolve_threshold(effective_method, threshold)
        effective_periods = _effective_period_count(rows, period_count)

        notes: list[str] = []
        if effective_periods < 2:
            return {
                "degraded": True,
                "method": effective_method,
                "threshold": effective_threshold,
                "period_count": effective_periods,
                "latest": None,
                "anomaly_periods": [],
                "notes": [_MISSING_PERIODS_NOTE],
                "conclusion": _MISSING_PERIODS_NOTE + "。",
            }

        latest = _latest_comparable_row(rows)
        if latest is None:
            notes.append("没有可比较的历史周期，无法计算环比。")
            return {
                "degraded": True,
                "method": effective_method,
                "threshold": effective_threshold,
                "period_count": effective_periods,
                "latest": None,
                "anomaly_periods": [],
                "notes": notes,
                "conclusion": "".join(notes),
            }

        significance_enabled = effective_periods >= minimum
        significant = latest.get("is_significant") if significance_enabled else None
        mad_score = to_float(latest.get("mad_score"))
        if significance_enabled and significant is None:
            # 兼容旧轨迹/外部结果：编译器未输出显著性时在引擎内重算（同一公式）
            history = finite_values(row.get("value") for row in rows)
            latest_value = to_float(latest.get("value"))
            mad_score = robust_zscore(latest_value, history) if latest_value is not None else None
            mad_threshold = self.settings.anomaly_mad_threshold
            if mad_score is not None:
                significant = abs(mad_score) >= mad_threshold
            elif latest_value is not None:
                standard = zscore(latest_value, history)
                significant = (
                    None
                    if standard is None
                    else abs(standard) >= self.settings.anomaly_zscore_threshold
                )
        anomaly_periods = [
            str(row.get("period"))
            for row in rows
            if row.get("is_anomaly")
            and row.get("previous_value") is not None
            and row.get("period") is not None
        ]

        previous = to_float(latest.get("previous_value"))
        if previous in (None, 0):
            notes.append("上期基数为 0 或缺失，变化率不可定义，已按绝对变化额判定。")
        zero_base_periods = [
            row
            for row in rows
            if to_float(row.get("previous_value")) == 0 and (to_float(row.get("value")) or 0) != 0
        ]
        if zero_base_periods and previous not in (None, 0):
            notes.append("历史序列中存在上期基数为 0 的周期，变化率不可定义，已按绝对变化额判定。")
        if significance_enabled:
            if significant is True:
                notes.append(
                    f"显著性：{effective_periods} 个周期，"
                    f"稳健 MAD 修正 z={_format_number(mad_score)}"
                    f"（阈值 {self.settings.anomaly_mad_threshold}），判定为显著异动。"
                )
            elif significant is False:
                notes.append(
                    f"显著性：{effective_periods} 个周期，统计口径下未达显著阈值"
                    f"（{self.settings.anomaly_mad_threshold}），仅按幅度给出结论。"
                )
            else:
                notes.append(
                    f"显著性：{effective_periods} 个周期，但序列离散度为 0，无法计算稳健 z 分数。"
                )
        else:
            notes.append(
                f"样本仅 {effective_periods} 个周期（<{minimum}），"
                "不做显著性判定，仅按幅度阈值判断。"
            )

        conclusion = _detect_conclusion(
            latest, effective_method, effective_threshold, significance_enabled, significant
        )
        return {
            "degraded": False,
            "method": effective_method,
            "threshold": effective_threshold,
            "period_count": effective_periods,
            "latest": dict(latest),
            "anomaly_periods": anomaly_periods,
            "notes": notes,
            "conclusion": conclusion,
        }

    # ------------------------------------------------------------------
    # 贡献度分解
    # ------------------------------------------------------------------
    def attribute(
        self,
        result: ExecutionStepResult,
        *,
        metric: str,
        metric_kind: str = "summable",
        period_count: int = 0,
        current: str | None = None,
        previous: str | None = None,
        top_k: int = 5,
    ) -> AttributionResult:
        """把 ``attribute`` 的明细行整理为贡献度排名与可下钻维度。"""
        rows = [row for row in result.rows if isinstance(row, Mapping)]
        # 编译器在每条结果行输出**筛选后**的周期数；它比列画像的全局周期数
        # 更可信（继承时间筛选后可能只剩 1 个周期，此时不存在「变化」）。
        # 0 表示未知（手工构造的测试行/旧轨迹），不能用它判定降级。
        row_period_counts = [
            int(row.get("period_count")) for row in rows if row.get("period_count") is not None
        ]
        effective_periods = (
            max(row_period_counts) if row_period_counts else max(0, int(period_count or 0))
        )
        degraded = bool(rows) and 0 < effective_periods < 2
        notes: list[str] = []
        grouped = _group_by_dimension(rows)
        ranking: list[dict[str, Any]] = []
        contributors: list[dict[str, Any]] = []

        for dimension, items in grouped.items():
            dimension_delta = _dimension_delta(items)
            gross = _dimension_gross(items)
            ordered = sorted(
                items, key=lambda item: abs(to_float(item.get("delta")) or 0.0), reverse=True
            )
            # 编译器补的「其他」是尾部成员的汇总桶，只用于可加性与证据表；
            # 它不是真实成员，不能参与 top_member / importance 计算，否则
            # 「100 个成员平均变化」的维度会因巨大的「其他」桶被误判为最集中维度。
            real_members = [item for item in ordered if str(item.get("member")) != "其他"]
            top = real_members[0] if real_members else None
            top_delta = abs(to_float(top.get("delta")) or 0.0) if top is not None else 0.0
            importance = top_delta / gross if gross > 0 else 0.0
            ranking.append(
                {
                    "dimension": dimension,
                    "importance": round(importance, 6),
                    "dimension_delta": dimension_delta,
                    "gross_delta": gross,
                    "top_member": str(top.get("member")) if top is not None else None,
                    "top_delta": to_float(top.get("delta")) if top is not None else None,
                    "member_count": len(items),
                }
            )
            for item in ordered:
                delta = to_float(item.get("delta")) or 0.0
                contributors.append(
                    {
                        "dimension": dimension,
                        "member": str(item.get("member")),
                        "current_value": to_float(item.get("current_value")),
                        "previous_value": to_float(item.get("previous_value")),
                        "delta": delta,
                        "contribution": _contribution(delta, gross),
                    }
                )

        ranking.sort(
            key=lambda item: (
                -float(item["importance"]),
                -abs(float(item["dimension_delta"])),
                str(item["dimension"]),
            )
        )
        contributors.sort(key=lambda item: abs(float(item["delta"])), reverse=True)
        recommended = str(ranking[0]["dimension"]) if ranking else None
        total_delta = float(ranking[0]["dimension_delta"]) if ranking else 0.0
        period_text = (
            f"{current} vs {previous}"
            if current is not None and previous is not None
            else "最近两个周期"
        )

        if not rows:
            notes.append("贡献度分解结果为空：可能筛选范围内没有可比较的数据。")
        if metric_kind != "summable":
            notes.append(
                f"「{metric}」的指标类型是 {metric_kind}，均值/比率类指标不满足可加性；"
                "结论仅作参考，建议改用可加口径（金额/数量）重新归因。"
            )
        zero_base = [
            item
            for item in contributors
            if (item["previous_value"] in (None, 0)) and (item["current_value"] or 0) != 0
        ]
        if zero_base:
            names = "、".join(item["member"] for item in zero_base[:3])
            notes.append(
                f"成员「{names}」上期基数为 0 或不存在，变化率不可定义，已按绝对贡献计算。"
            )
        disappeared = [
            item
            for item in contributors
            if (item["current_value"] in (None, 0)) and (item["previous_value"] or 0) != 0
        ]
        if disappeared:
            names = "、".join(item["member"] for item in disappeared[:3])
            notes.append(f"成员「{names}」本期为 0 或缺失（可能停售/未记录），按绝对贡献计算。")
        if len(ranking) > 1:
            totals = [float(item["dimension_delta"]) for item in ranking]
            spread = max(totals) - min(totals)
            base = max(abs(max(totals)), abs(min(totals)), 1e-9)
            if spread / base > 0.005:
                notes.append("各维度总变化不一致（可能存在缺失成员或不完整周期），请结合明细核对。")
        if any(item["member"] == "其他" for item in contributors):
            notes.append(
                "部分尾部成员已合并为「其他」汇总桶；输出成员 Δ 之和仍等于维度总变化，"
                "可与证据表/瀑布图逐项对账。"
            )
        if degraded:
            notes.insert(
                0,
                f"筛选范围内仅有 {effective_periods} 个周期（<2），无法构成时间对比；"
                "已降级为截面分析，成员值不能当作「变化贡献」。",
            )
            # 周期不足时不存在可信的变化额与贡献排名：不要把整期值当变化额
            ranking = []
            recommended = None
            total_delta = 0.0
        else:
            if top_k > 0 and len(contributors) < top_k and len(rows) < top_k:
                notes.append(f"可分解成员少于 top_k={top_k}，已返回全部成员。")

        return AttributionResult(
            metric=metric,
            period=period_text,
            total_delta=round(total_delta, 6),
            contributors=contributors,
            dimension_ranking=ranking,
            notes=_dedup(notes),
            recommended_dimension=recommended,
            period_count=effective_periods,
            metric_kind=metric_kind,
            degraded=degraded,
        )

    # ------------------------------------------------------------------
    # 下钻建议
    # ------------------------------------------------------------------
    def suggest_drilldown(self, attribution: AttributionResult) -> list[str]:
        """按维度重要性给出最值得下钻的维度（最多 3 个）。"""
        dimensions: list[str] = []
        for item in attribution.dimension_ranking:
            name = str(item.get("dimension") or "").strip()
            if name and name not in dimensions:
                dimensions.append(name)
            if len(dimensions) >= 3:
                break
        return dimensions

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _resolve_threshold(self, method: str, threshold: float | None) -> float:
        if threshold is not None:
            return float(threshold)
        if method == "zscore":
            return float(self.settings.anomaly_zscore_threshold)
        if method == "mad":
            return float(self.settings.anomaly_mad_threshold)
        return float(self.settings.anomaly_ratio_threshold)


# ---------------------------------------------------------------------------
# 模块级工具
# ---------------------------------------------------------------------------


def _effective_period_count(rows: list[Mapping[str, Any]], fallback: int) -> int:
    """编译器会在每行输出 ``period_count``；优先使用实际执行的周期数。"""
    counts = [int(row.get("period_count")) for row in rows if row.get("period_count") is not None]
    if counts:
        return max(counts)
    return max(0, int(fallback or 0))


def _latest_comparable_row(rows: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """按周期值本身取最新行，而不是依赖数组末行。

    执行器已不再截断异动序列，但排序责任仍留给 insight：SQL 的 ORDER BY
    可能因方言/展示层重排而丢失，按 ``period`` 取最大值才是最新周期的
    唯一确定口径（ISO 日期/年月/年格式的字符串序与时间序一致）。
    """
    candidates = [
        row
        for row in rows
        if row.get("previous_value") is not None and to_float(row.get("value")) is not None
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda row: str(row.get("period") or ""))


def _group_by_dimension(rows: list[Mapping[str, Any]]) -> OrderedDict[str, list[Mapping[str, Any]]]:
    grouped: OrderedDict[str, list[Mapping[str, Any]]] = OrderedDict()
    for row in rows:
        dimension = str(row.get("dimension") or "维度")
        grouped.setdefault(dimension, []).append(row)
    return grouped


def _dimension_delta(items: list[Mapping[str, Any]]) -> float:
    if items and items[0].get("dimension_delta") is not None:
        return float(to_float(items[0].get("dimension_delta")) or 0.0)
    return sum(to_float(item.get("delta")) or 0.0 for item in items)


def _dimension_gross(items: list[Mapping[str, Any]]) -> float:
    if items and items[0].get("dimension_gross") is not None:
        return float(to_float(items[0].get("dimension_gross")) or 0.0)
    return sum(abs(to_float(item.get("delta")) or 0.0) for item in items)


def _contribution(delta: float, gross: float) -> float:
    if gross == 0:
        return 0.0
    return round(delta / gross, 6)


def _detect_conclusion(
    latest: Mapping[str, Any],
    method: str,
    threshold: float,
    significance_enabled: bool,
    significant: Any,
) -> str:
    period = latest.get("period")
    value = _format_number(latest.get("value"))
    delta = latest.get("delta")
    rate = to_float(latest.get("change_rate"))
    parts = [f"最近周期（{period}）指标为 {value}"]
    if delta is not None:
        parts.append(f"环比变化 {_format_number(delta)}")
    if rate is not None:
        parts.append(f"变化率 {_format_percent(rate)}")
    if latest.get("is_anomaly"):
        parts.append(
            f"超过{_method_label(method)}阈值 {_format_threshold(method, threshold)}，判定为异动"
        )
    else:
        parts.append(f"未超过{_method_label(method)}阈值 {_format_threshold(method, threshold)}")
    if significance_enabled:
        parts.append("统计显著性判定为显著" if significant is True else "统计显著性未达阈值")
    else:
        parts.append("周期数不足，未做显著性判定")
    return "；".join(parts) + "。"


def _method_label(method: str) -> str:
    return {"ratio": "环比", "zscore": "z-score", "mad": "稳健 MAD"}.get(method, "环比")


def _format_threshold(method: str, threshold: float) -> str:
    if method == "ratio":
        return f"{threshold * 100:.1f}%"
    return f"{threshold:g}"


def _format_number(value: Any) -> str:
    number = to_float(value)
    if number is None:
        return "—"
    if number.is_integer():
        return f"{int(number):,}"
    return f"{number:,.2f}".rstrip("0").rstrip(".")


def _format_percent(value: float) -> str:
    return f"{value * 100:.1f}%"


def _dedup(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


__all__ = ["InsightServiceImpl"]
