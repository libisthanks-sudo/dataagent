"""执行上下文：把列画像（``column_profiles``）规整为校验/编译可用的结构。

profile 映射约定（由 API/编排层组装）::

    {
      "dataset_id": "...",
      "version": 1,
      "tables": [
        {
          "name": "销售明细",
          "internal_name": "table_1",
          "columns": [ { ...列画像 dict... } ]
        }
      ]
    }
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.domain.execution.sql import quote_ident
from app.errors import PlanValidationError


def normalize_name(name: str) -> str:
    """列名归一化：去空白、转小写、去掉常见分隔符。"""
    return "".join(
        ch
        for ch in str(name).strip().lower()
        if ch not in {" ", "\t", "-", "_", "（", "）", "(", ")"}
    )


@dataclass(slots=True)
class ColumnInfo:
    name: str
    semantic_type: str
    dtype: str
    profile: dict[str, Any] = field(default_factory=dict)

    @property
    def temporal(self) -> dict[str, Any]:
        value = self.profile.get("temporal")
        return value if isinstance(value, dict) else {}

    @property
    def categorical(self) -> dict[str, Any]:
        value = self.profile.get("categorical")
        return value if isinstance(value, dict) else {}

    @property
    def metric(self) -> dict[str, Any]:
        value = self.profile.get("metric")
        return value if isinstance(value, dict) else {}

    @property
    def synonyms(self) -> list[str]:
        raw = self.profile.get("business_synonyms") or []
        return [str(item) for item in raw if isinstance(item, str)]

    @property
    def metric_kind(self) -> str:
        return str(self.metric.get("metric_kind") or "summable")

    @property
    def is_numeric(self) -> bool:
        return self.dtype in {"int", "float"} or self.semantic_type in {"metric", "numeric"}

    @property
    def is_temporal(self) -> bool:
        return self.semantic_type == "temporal" or self.dtype == "datetime"

    @property
    def is_dimension(self) -> bool:
        return self.semantic_type in {"categorical", "temporal", "id", "text"}

    def enum_values(self) -> list[str] | None:
        """类别列枚举值；画像被截断时返回 None（无法完整校验，不误杀）。"""
        categorical = self.categorical
        if not categorical:
            return None
        if categorical.get("truncated"):
            return None
        values = categorical.get("values") or []
        return [str(item.get("value")) for item in values if isinstance(item, dict)]


@dataclass(slots=True)
class TableInfo:
    name: str
    internal_name: str
    columns: list[ColumnInfo]

    def column_map(self) -> dict[str, ColumnInfo]:
        return {column.name: column for column in self.columns}

    def resolve_column(self, phrase: str) -> tuple[ColumnInfo | None, str | None]:
        """解析列名：精确 → 忽略大小写 → 归一化 → 业务同义词。

        返回 ``(列, 错误信息)``；错误信息在歧义时给出候选，便于 LLM 修正。
        """
        text = str(phrase or "").strip()
        if not text:
            return None, "列名不能为空"
        names = self.column_map()
        if text in names:
            return names[text], None
        lowered = {name.strip().lower(): column for name, column in names.items()}
        if text.lower() in lowered:
            return lowered[text.lower()], None
        normalized = {normalize_name(name): column for name, column in names.items()}
        if normalize_name(text) in normalized:
            return normalized[normalize_name(text)], None
        # 业务同义词（如「营业额」→「收入」）
        matches = [
            column
            for column in self.columns
            if any(normalize_name(syn) == normalize_name(text) for syn in column.synonyms)
        ]
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            candidates = "、".join(column.name for column in matches)
            return None, f"列名「{text}」存在歧义，可能是：{candidates}；请使用完整列名"
        available = "、".join(column.name for column in self.columns[:20])
        return None, f"列「{text}」不存在；可用列：{available}"


@dataclass(slots=True)
class DatasetProfile:
    dataset_id: str
    version: int
    tables: list[TableInfo]

    def resolve_table(self, name: str | None) -> tuple[TableInfo | None, str | None]:
        if not self.tables:
            return None, "数据集没有可用的表"
        if not name:
            return self.tables[0], None
        text = str(name).strip()
        for table in self.tables:
            if text in {table.name, table.internal_name}:
                return table, None
        available = "、".join(table.name for table in self.tables)
        return None, f"表「{text}」不存在；可用表：{available}"

    def table_names(self) -> list[str]:
        return [table.name for table in self.tables]


def build_dataset_profile(profile: Mapping[str, Any]) -> DatasetProfile:
    """从映射构建执行上下文；结构不合法即抛 ``PlanValidationError``。"""
    if not isinstance(profile, Mapping):
        raise PlanValidationError("缺少列画像上下文，无法校验分析计划")
    tables_raw = profile.get("tables")
    if not isinstance(tables_raw, (list, tuple)) or not tables_raw:
        raise PlanValidationError("数据集没有列画像，无法执行分析计划")
    tables: list[TableInfo] = []
    for table_raw in tables_raw:
        if not isinstance(table_raw, Mapping):
            continue
        name = str(table_raw.get("name") or "")
        internal_name = str(table_raw.get("internal_name") or "")
        columns_raw = table_raw.get("columns")
        if not name or not internal_name or not isinstance(columns_raw, (list, tuple)):
            raise PlanValidationError(
                "列画像上下文不完整（缺少表名/内部表名/列信息）",
                details={"table": name or None},
            )
        columns: list[ColumnInfo] = []
        for column_raw in columns_raw:
            if not isinstance(column_raw, Mapping):
                continue
            column_name = str(column_raw.get("name") or "")
            if not column_name:
                continue
            columns.append(
                ColumnInfo(
                    name=column_name,
                    semantic_type=str(column_raw.get("semantic_type") or "text"),
                    dtype=str(column_raw.get("dtype") or "string"),
                    profile=dict(column_raw),
                )
            )
        if not columns:
            raise PlanValidationError(f"表「{name}」没有列画像", details={"table": name})
        tables.append(TableInfo(name=name, internal_name=internal_name, columns=columns))
    if not tables:
        raise PlanValidationError("数据集没有可执行的表")
    return DatasetProfile(
        dataset_id=str(profile.get("dataset_id") or ""),
        version=int(profile.get("version") or 1),
        tables=tables,
    )


def table_reference(table: TableInfo) -> str:
    """编译 SQL 中引用的 DuckDB 表名（执行器按 Parquet 快照建同名视图）。"""
    return quote_ident(table.internal_name)


__all__ = [
    "ColumnInfo",
    "DatasetProfile",
    "TableInfo",
    "build_dataset_profile",
    "normalize_name",
    "table_reference",
]
