"""业务同义词与 NL→列解析测试。"""

from __future__ import annotations

from app.domain.semantics.synonyms import normalize_name, resolve_column, synonyms_for


def test_normalize_name() -> None:
    assert normalize_name("销售额（万元）") == "销售额万元"
    assert normalize_name("Sales_Amount") == "salesamount"


def test_synonyms_for_canonical_column() -> None:
    synonyms = synonyms_for("收入")
    assert "营业额" in synonyms
    assert "销售额" in synonyms


def test_synonyms_for_alias_column() -> None:
    synonyms = synonyms_for("销售额")
    assert "收入" in synonyms
    assert synonyms[0] == "收入"


def test_synonyms_unknown_column() -> None:
    assert synonyms_for("某个随机列") == []


def test_resolve_column_exact_name() -> None:
    profiles = [{"table": "销售", "column": "收入", "business_synonyms": ["营业额"]}]
    ref = resolve_column("收入", profiles)
    assert ref is not None
    assert (ref.table, ref.column, ref.matched_by) == ("销售", "收入", "name")


def test_resolve_column_synonym() -> None:
    profiles = [{"table": "销售", "column": "收入", "business_synonyms": ["营业额", "销售额"]}]
    ref = resolve_column("营业额", profiles)
    assert ref is not None
    assert ref.column == "收入"
    assert ref.matched_by == "synonym"
    assert ref.confidence == 0.9


def test_resolve_column_substring() -> None:
    profiles = [
        {"table": "销售", "column": "收入", "business_synonyms": []},
        {"table": "销售", "column": "收入占比", "business_synonyms": []},
    ]
    ref = resolve_column("华东收入占比是多少", profiles)
    assert ref is not None
    assert ref.column == "收入占比"


def test_resolve_column_not_found() -> None:
    assert resolve_column("天气", [{"table": "t", "column": "收入"}]) is None
