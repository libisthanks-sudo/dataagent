"""Insight 洞察：异动检测、贡献度分解（attribution）、下钻维度推荐。

接口见 ``app.domain.interfaces.InsightService``；本模块是纯计算层，
不依赖数据库与其他领域模块的实现。
"""

from app.domain.insight.service import InsightServiceImpl
from app.domain.insight.statistics import (
    median,
    median_absolute_deviation,
    robust_zscore,
    zscore,
)

__all__ = [
    "InsightServiceImpl",
    "median",
    "median_absolute_deviation",
    "robust_zscore",
    "zscore",
]
