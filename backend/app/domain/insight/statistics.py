"""洞察算法使用的纯统计工具（无第三方依赖，便于固定夹具单测）。

异动检测的显著性判定采用两种互补口径（架构文档 2.4）：

- **z-score**：``(x − mean) / stddev``，对近正态、样本充足的数据敏感；
- **稳健 MAD**：``0.6745 × (x − median) / MAD``，对离群点与偏态更稳健。

两者都只在周期数 ≥ 8 时启用；不足 8 个周期只输出幅度结论，避免小样本
上的伪显著。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

# 修正系数：使 MAD 在正态分布下与标准差可比（1 / 0.6745 ≈ 1.4826）
_MAD_TO_SIGMA = 0.6744897501960817


def to_float(value: object) -> float | None:
    """把 JSON/DB 中的数值安全转成 float；布尔、NaN、Inf 视为缺失。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def median(values: Sequence[float]) -> float | None:
    """中位数；空序列返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def median_absolute_deviation(values: Sequence[float]) -> float | None:
    """MAD = median(|x_i − median(x)|)；空序列返回 None。"""
    center = median(values)
    if center is None:
        return None
    return median([abs(value - center) for value in values])


def mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def sample_stddev(values: Sequence[float]) -> float | None:
    """样本标准差（n−1）；样本 < 2 或方差为 0 时返回 None。"""
    if len(values) < 2:
        return None
    center = mean(values)
    if center is None:
        return None
    variance = sum((value - center) ** 2 for value in values) / (len(values) - 1)
    if variance <= 0:
        return None
    return math.sqrt(variance)


def zscore(value: float, history: Sequence[float]) -> float | None:
    """标准 z-score；标准差为 0 或样本不足时返回 None。"""
    deviation = sample_stddev(history)
    center = mean(history)
    if deviation is None or center is None:
        return None
    return (value - center) / deviation


def robust_zscore(value: float, history: Sequence[float]) -> float | None:
    """稳健 z 分数（修正 MAD）；MAD 为 0 或样本不足时返回 None。

    与 SQL 中的 ``mad_score`` 保持同一公式（0.6745 × (x − median) / MAD），
    保证引擎内外的结论可核对。
    """
    if len(history) < 2:
        return None
    center = median(history)
    mad = median_absolute_deviation(history)
    if center is None or mad is None or mad == 0:
        return None
    return _MAD_TO_SIGMA * (value - center) / mad


def finite_values(values: Iterable[object]) -> list[float]:
    """过滤出有限数值列表。"""
    result: list[float] = []
    for value in values:
        number = to_float(value)
        if number is not None:
            result.append(number)
    return result


__all__ = [
    "finite_values",
    "mean",
    "median",
    "median_absolute_deviation",
    "robust_zscore",
    "sample_stddev",
    "to_float",
    "zscore",
]
