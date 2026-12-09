"""列语义分类与指标元信息推断（架构文档 2.5）。

输入是已计算的列事实（dtype / 基数 / 时间格式等），输出 semantic_type 与
metric_kind 等下游（计划生成、编译校验、图表选择）依赖的元数据。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.domain.interfaces import DType, MetricKind, SemanticType
from app.domain.semantics.dates import DatePattern, header_is_temporal
from app.domain.semantics.synonyms import normalize_name

_ID_TOKEN_PATTERN = re.compile(r"(^|[_\-])(id|no|code|uuid|guid)$")
_ID_WORDS = (
    "编号",
    "序号",
    "编码",
    "代码",
    "工号",
    "身份证",
    "手机号",
    "电话",
    "订单号",
    "流水号",
    "条码",
    "sku",
    "uuid",
    "guid",
)
_CATEGORY_WORDS = (
    "区域",
    "地区",
    "大区",
    "渠道",
    "产品",
    "商品",
    "类别",
    "品类",
    "类型",
    "状态",
    "城市",
    "省份",
    "品牌",
    "部门",
    "团队",
    "等级",
    "级别",
    "来源",
    "分组",
    "名称",
    "性别",
    "行业",
    "是否",
    "region",
    "channel",
    "product",
    "category",
    "status",
    "city",
    "province",
    "brand",
    "dept",
    "group",
    "name",
    "gender",
    "industry",
)
_METRIC_WORDS = (
    "收入",
    "营业额",
    "销售额",
    "营收",
    "金额",
    "成本",
    "费用",
    "利润",
    "毛利",
    "单价",
    "价格",
    "数量",
    "销量",
    "单量",
    "订单",
    "用户",
    "客户",
    "人数",
    "次数",
    "评分",
    "分数",
    "库存",
    "折扣",
    "gmv",
    "revenue",
    "sales",
    "amount",
    "price",
    "cost",
    "profit",
    "qty",
    "quantity",
    "count",
    "orders",
    "users",
    "score",
    "rate",
    "ratio",
    "percent",
    "margin",
)
_RATIO_WORDS = ("率", "占比", "比例", "百分比", "ratio", "percent", "pct", "share", "margin_rate")
_AVG_WORDS = (
    "单价",
    "均价",
    "平均",
    "人均",
    "客单价",
    "评分",
    "分数",
    "折扣",
    "avg",
    "mean",
    "价格",
)
_AMOUNT_WORDS = (
    "金额",
    "收入",
    "营业额",
    "销售额",
    "营收",
    "成本",
    "利润",
    "毛利",
    "费用",
    "单价",
    "价格",
    "gmv",
    "revenue",
    "sales",
    "amount",
    "price",
    "cost",
    "profit",
    "margin",
)
_COUNT_WORDS = (
    "数量",
    "销量",
    "单量",
    "订单数",
    "人数",
    "用户数",
    "客户数",
    "次数",
    "count",
    "qty",
    "quantity",
    "orders",
    "users",
    "volume",
)


@dataclass(slots=True)
class ColumnFacts:
    """分类所需的列事实（均由画像器在采样数据上计算）。"""

    name: str
    dtype: DType
    non_null: int
    distinct_count: int
    distinct_ratio: float
    avg_length: float | None = None
    min_number: float | None = None
    max_number: float | None = None
    temporal_format: str | None = None  # excel_serial / YYYY / YYYYMMDD / YYYYMM
    date_pattern: DatePattern | None = None  # 字符串日期列检测结果


@dataclass(slots=True)
class SemanticDecision:
    semantic_type: SemanticType
    temporal_format: str | None = None
    date_pattern: DatePattern | None = None
    metric: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)


def is_id_name(column_name: str) -> bool:
    name = normalize_name(column_name)
    if not name:
        return False
    if _ID_TOKEN_PATTERN.search(name):
        return True
    # 中文列名常直接拼接 ID（如「客户ID」「订单id」）
    if name.endswith("id") and len(name) <= 20:
        return True
    return any(word in name for word in _ID_WORDS)


def is_category_name(column_name: str) -> bool:
    name = normalize_name(column_name)
    return any(word in name for word in _CATEGORY_WORDS)


def is_metric_name(column_name: str) -> bool:
    name = normalize_name(column_name)
    return any(word in name for word in _METRIC_WORDS)


def metric_details(column_name: str) -> dict[str, Any]:
    """推断 metric_kind / 默认聚合 / 单位猜测。"""
    name = normalize_name(column_name)
    if any(word in name for word in _RATIO_WORDS):
        kind: MetricKind = "ratio"
    elif any(word in name for word in _AVG_WORDS):
        kind = "avg"
    else:
        kind = "summable"

    if kind == "ratio":
        unit = "percentage"
    elif any(word in name for word in _AMOUNT_WORDS):
        unit = "amount"
    elif any(word in name for word in _COUNT_WORDS):
        unit = "count"
    else:
        unit = "unknown"

    return {
        "metric_kind": kind,
        "default_agg": "sum" if kind == "summable" else "avg",
        "unit_guess": unit,
    }


def classify_column(
    facts: ColumnFacts,
    *,
    categorical_ratio_threshold: float = 0.5,
) -> SemanticDecision:
    """按「时间 → 标识 → 分类 → 指标」的优先级做语义分类。"""
    name = facts.name

    # 1) 时间列：datetime 原生类型 / 字符串日期格式 / 数字日期（Excel 序列号等）
    if facts.dtype == "datetime":
        return SemanticDecision(semantic_type="temporal", temporal_format="datetime")
    if facts.dtype == "string" and facts.date_pattern is not None:
        return SemanticDecision(
            semantic_type="temporal",
            temporal_format=facts.date_pattern.key,
            date_pattern=facts.date_pattern,
        )
    if facts.dtype in ("int", "float") and facts.temporal_format:
        return SemanticDecision(
            semantic_type="temporal",
            temporal_format=facts.temporal_format,
        )

    # 2) 标识列
    if is_id_name(name):
        return SemanticDecision(semantic_type="id")

    # 3) 布尔列 → 分类（true/false 枚举）
    if facts.dtype == "bool":
        return SemanticDecision(semantic_type="categorical")

    # 4) 数值列 → 指标（年份等已在上方处理）
    if facts.dtype in ("int", "float"):
        return SemanticDecision(semantic_type="metric", metric=metric_details(name))

    # 5) 字符串列：列名提示 → 低基数 → 自由文本
    #    纯高基数不算 id（自由文本也可能唯一），id 只按列名语义判定。
    if facts.dtype == "string":
        if is_category_name(name):
            return SemanticDecision(semantic_type="categorical")
        if facts.distinct_ratio <= categorical_ratio_threshold:
            return SemanticDecision(semantic_type="categorical")
        return SemanticDecision(semantic_type="text")

    return SemanticDecision(semantic_type="text")


def temporal_format_from_numbers(
    column_name: str, values: list[Any], *, is_integer: bool
) -> str | None:
    """数字型时间列识别（Excel 序列号 / YYYY / YYYYMMDD / YYYYMM）。"""
    if not header_is_temporal(column_name):
        return None
    from app.domain.semantics.dates import (  # 局部导入避免循环
        looks_like_excel_serial,
        looks_like_year_numbers,
        looks_like_yyyymmdd_numbers,
    )

    if is_integer and looks_like_year_numbers(values):
        return "YYYY"
    if is_integer and looks_like_yyyymmdd_numbers(values):
        return "YYYYMMDD"
    if looks_like_excel_serial(values):
        return "excel_serial"
    return None


__all__ = [
    "ColumnFacts",
    "SemanticDecision",
    "classify_column",
    "is_category_name",
    "is_id_name",
    "is_metric_name",
    "metric_details",
    "temporal_format_from_numbers",
]
