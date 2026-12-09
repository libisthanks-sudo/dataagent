"""业务同义词表与自然语言 → 列解析。

MVP 内置常见业务映射（如「营业额 → 收入」）；用户自定义同义词（P1 界面补充）
在调用侧与内置表合并后传入。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from app.domain.interfaces import ColumnRef

# 规范名 → 内置别名（中英文）
BUILTIN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "收入": (
        "营业额",
        "销售额",
        "营收",
        "营收额",
        "销售收入",
        "销售额度",
        "revenue",
        "sales",
        "sales_amount",
        "turnover",
    ),
    "成本": ("费用", "成本额", "支出", "cost", "expense"),
    "利润": ("毛利", "净利", "利润额", "profit", "margin"),
    "订单量": ("订单数", "订单数量", "单量", "orders", "order_count", "order_qty"),
    "用户数": ("用户量", "客户数", "活跃用户数", "users", "user_count", "customers"),
    "单价": ("价格", "售价", "unit_price", "price"),
    "客单价": ("平均订单金额", "aov", "avg_order_value"),
    "数量": ("销量", "qty", "quantity", "volume", "销售数量"),
    "区域": ("地区", "大区", "销售区域", "region", "area"),
    "渠道": ("销售渠道", "channel", "source_channel"),
    "产品": ("商品", "货品", "product", "item", "sku_name"),
    "类别": ("品类", "分类", "category", "class"),
    "时间": ("日期", "date", "time", "月份", "month", "周期"),
    "利润率": ("毛利率", "净利率", "margin_rate", "profit_rate"),
    "增长率": ("增速", "同比增速", "growth_rate"),
    "占比": ("比例", "百分比", "份额", "share", "ratio", "percent"),
}

_NORMALIZE_PATTERN = re.compile(r"[\s_\-（）()【】\[\]·.]")


def normalize_name(name: str) -> str:
    """列名归一化：去空白/下划线/连字符/常见括号，转小写。"""
    return _NORMALIZE_PATTERN.sub("", (name or "").strip().lower())


def synonyms_for(column_name: str) -> list[str]:
    """返回某列的业务同义词（不含列名自身）。"""
    normalized = normalize_name(column_name)
    if not normalized:
        return []
    for canonical, aliases in BUILTIN_SYNONYMS.items():
        canonical_norm = normalize_name(canonical)
        alias_norms = [normalize_name(alias) for alias in aliases]
        if normalized == canonical_norm:
            return list(aliases)
        if normalized in alias_norms:
            others = [canonical] + [
                alias
                for alias, alias_norm in zip(aliases, alias_norms, strict=True)
                if alias_norm != normalized
            ]
            return others
    return []


def resolve_column(
    phrase: str,
    profiles: Iterable[Mapping[str, Any]],
) -> ColumnRef | None:
    """在列画像中把自然语言短语解析为列引用。

    ``profiles`` 每项至少包含 ``table``/``column``，可选 ``synonyms``。
    匹配顺序：列名精确 → 同义词精确 → 归一化列名 → 子串包含。
    """
    target = normalize_name(phrase)
    if not target:
        return None

    candidates: list[tuple[str, str, list[str]]] = []
    for profile in profiles:
        column = str(profile.get("column") or profile.get("name") or "")
        table = str(profile.get("table") or "")
        raw_synonyms = profile.get("business_synonyms") or profile.get("synonyms") or []
        synonyms = [str(item) for item in raw_synonyms]
        candidates.append((table, column, synonyms))

    # 1) 列名精确
    for table, column, _synonyms in candidates:
        if normalize_name(column) == target:
            return ColumnRef(table=table, column=column, confidence=1.0, matched_by="name")

    # 2) 同义词精确
    for table, column, synonyms in candidates:
        if any(normalize_name(synonym) == target for synonym in synonyms):
            return ColumnRef(table=table, column=column, confidence=0.9, matched_by="synonym")

    # 3) 子串包含（取最长命中，避免「收入」命中「收入占比」之外的歧义）
    best: ColumnRef | None = None
    for table, column, synonyms in candidates:
        terms = [column, *synonyms]
        for term in terms:
            normalized_term = normalize_name(term)
            if not normalized_term:
                continue
            if normalized_term in target or target in normalized_term:
                confidence = 0.7 if normalized_term in target else 0.5
                if best is None or len(normalized_term) > len(best.column):
                    best = ColumnRef(
                        table=table,
                        column=column,
                        confidence=confidence,
                        matched_by="normalized" if confidence >= 0.7 else "fuzzy",
                    )
    return best


__all__ = ["BUILTIN_SYNONYMS", "normalize_name", "resolve_column", "synonyms_for"]
