"""列画像器（架构文档 2.5）。

对每张表的 Parquet 快照做采样画像：
- ≤ 10 万行：全量
- > 10 万行：前 10 万行 + 其余行按等距均匀抽样，并在画像上标注置信度

输出字段覆盖 semantic_type / dtype / 时间补充 / 枚举值 / 数值统计 /
metric_kind / 业务同义词，持久化由调用方写入 column_profiles。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import duckdb

from app.config import Settings
from app.domain.interfaces import (
    ColumnProfileData,
    DType,
    TableArtifact,
    TableProfileData,
)
from app.domain.semantics.dates import (
    DatePattern,
    derive_granularity,
    detect_date_format,
    excel_serial_to_datetime,
    truncate_period,
    try_parse_pattern,
)
from app.domain.semantics.inference import (
    ColumnFacts,
    SemanticDecision,
    classify_column,
    temporal_format_from_numbers,
)
from app.domain.semantics.synonyms import synonyms_for
from app.errors import ProfileError

_TEMPORAL_DISTINCT_LIMIT = 2000
_SAMPLE_DETECT_LIMIT = 1000


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


_DUCKDB_KIND_MAP = {
    "BIGINT": "int",
    "INTEGER": "int",
    "SMALLINT": "int",
    "TINYINT": "int",
    "HUGEINT": "int",
    "UBIGINT": "int",
    "UINTEGER": "int",
    "USMALLINT": "int",
    "UTINYINT": "int",
    "DOUBLE": "float",
    "FLOAT": "float",
    "REAL": "float",
    "DECIMAL": "float",
    "BOOLEAN": "bool",
    "DATE": "datetime",
    "TIMESTAMP": "datetime",
    "TIMESTAMP WITH TIME ZONE": "datetime",
    "TIMESTAMP_NS": "datetime",
    "TIMESTAMP_MS": "datetime",
    "TIMESTAMP_S": "datetime",
}


def duckdb_type_to_dtype(raw_type: str) -> DType:
    upper = raw_type.upper()
    if upper.startswith("DECIMAL") or upper.startswith("NUMERIC"):
        return "float"
    return _DUCKDB_KIND_MAP.get(upper, "string")  # type: ignore[return-value]


@dataclass(slots=True)
class _TableSample:
    total_rows: int
    sampled_rows: int
    strategy: str
    confidence: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "total_rows": self.total_rows,
            "sampled_rows": self.sampled_rows,
            "confidence": round(self.confidence, 4),
        }


@dataclass(slots=True)
class _RawStats:
    total: int
    non_null: int
    distinct_count: int
    min_raw: Any = None
    max_raw: Any = None
    avg_length: float | None = None
    numeric: dict[str, Any] | None = None
    enum_values: list[dict[str, Any]] = field(default_factory=list)
    enum_truncated: bool = False
    sample_values: list[str] = field(default_factory=list)

    @property
    def null_count(self) -> int:
        return self.total - self.non_null

    @property
    def null_rate(self) -> float:
        return round(self.null_count / self.total, 6) if self.total else 0.0

    @property
    def cardinality_ratio(self) -> float:
        return round(self.distinct_count / self.non_null, 6) if self.non_null else 0.0


class Profiler:
    """基于 DuckDB 的列画像实现。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------
    def profile(self, tables: list[TableArtifact]) -> list[TableProfileData]:
        if not tables:
            return []
        conn = duckdb.connect()
        try:
            conn.execute("SET TimeZone='UTC'")
            return [self._profile_table(conn, table) for table in tables]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 单表画像
    # ------------------------------------------------------------------
    def _profile_table(
        self, conn: duckdb.DuckDBPyConnection, table: TableArtifact
    ) -> TableProfileData:
        try:
            total_rows = self._create_sample(conn, table)
            sample = self._sample_info(conn, total_rows)
            columns = [
                self._profile_column(conn, table, column_meta, index, sample)
                for index, column_meta in enumerate(table.columns)
            ]
            return TableProfileData(
                table_name=table.name,
                row_count=sample.total_rows,
                sample=sample.as_dict(),
                columns=columns,
            )
        except duckdb.Error as exc:  # pragma: no cover - SQL 级异常的兜底
            raise ProfileError(
                f"表「{table.name}」画像失败：{exc}", details={"table": table.name}
            ) from exc

    def _create_sample(self, conn: duckdb.DuckDBPyConnection, table: TableArtifact) -> int:
        view = quote_ident(f"__view_{table.position}")
        parquet = quote_literal(str(table.parquet_path))
        conn.execute(f"CREATE OR REPLACE VIEW {view} AS SELECT * FROM read_parquet({parquet})")
        total = int(conn.execute(f"SELECT count(*) FROM {view}").fetchone()[0])  # type: ignore[index]
        first_limit = self.settings.profile_full_limit
        extra_limit = self.settings.profile_hybrid_sample

        conn.execute("DROP TABLE IF EXISTS __sample")
        if total <= first_limit:
            conn.execute(f"CREATE TEMP TABLE __sample AS SELECT * FROM {view}")
        else:
            stride = max(1, math.ceil((total - first_limit) / max(extra_limit, 1)))
            conn.execute(
                f"""
                CREATE TEMP TABLE __sample AS
                WITH numbered AS (
                    SELECT *, row_number() OVER () AS __rid FROM {view}
                )
                SELECT * EXCLUDE (__rid) FROM numbered
                WHERE __rid <= {first_limit}
                   OR (__rid > {first_limit} AND ((__rid - {first_limit} - 1) % {stride}) = 0)
                """
            )
        conn.execute(f"DROP VIEW IF EXISTS {view}")
        return total

    def _sample_info(self, conn: duckdb.DuckDBPyConnection, total: int) -> _TableSample:
        sampled = int(
            conn.execute('SELECT count(*) FROM "__sample"').fetchone()[0]  # type: ignore[index]
        )
        full = total <= self.settings.profile_full_limit
        strategy = "full" if full else "hybrid"
        confidence = 1.0 if full or total == 0 else min(1.0, sampled / total)
        return _TableSample(
            total_rows=total, sampled_rows=sampled, strategy=strategy, confidence=confidence
        )

    # ------------------------------------------------------------------
    # 单列画像
    # ------------------------------------------------------------------
    def _profile_column(
        self,
        conn: duckdb.DuckDBPyConnection,
        table: TableArtifact,
        column_meta: dict[str, Any],
        position: int,
        sample: _TableSample,
    ) -> ColumnProfileData:
        name = str(column_meta.get("name") or f"column_{position + 1}")
        dtype: DType = column_meta.get("dtype") or "string"  # type: ignore[assignment]
        temporal_format = column_meta.get("temporal_format")

        stats = self._collect_stats(conn, name, dtype)

        # 时间格式识别（字符串列 / 数字日期列）
        date_pattern: DatePattern | None = None
        if dtype == "string" and stats.distinct_count > 0:
            candidates = self._detect_string_values(conn, name)
            date_pattern = detect_date_format(candidates, column_name=name)
        elif dtype in ("int", "float") and not temporal_format:
            numeric_values = self._detect_numeric_values(conn, name)
            temporal_format = temporal_format_from_numbers(
                name, numeric_values, is_integer=dtype == "int"
            )

        facts = ColumnFacts(
            name=name,
            dtype=dtype,
            non_null=stats.non_null,
            distinct_count=stats.distinct_count,
            distinct_ratio=stats.cardinality_ratio,
            avg_length=stats.avg_length,
            min_number=self._as_number(stats.min_raw),
            max_number=self._as_number(stats.max_raw),
            temporal_format=temporal_format,
            date_pattern=date_pattern,
        )
        decision = classify_column(
            facts,
            categorical_ratio_threshold=self.settings.categorical_ratio_threshold,
        )

        profile: dict[str, Any] = {
            "name": name,
            "position": position,
            "dtype": dtype,
            "semantic_type": decision.semantic_type,
            "null_count": stats.null_count,
            "null_rate": stats.null_rate,
            "distinct_count": stats.distinct_count,
            "cardinality_ratio": stats.cardinality_ratio,
            "samples": stats.sample_values,
            "business_synonyms": synonyms_for(name),
            "sampled": sample.strategy != "full",
            "confidence": round(sample.confidence, 4),
        }

        if decision.semantic_type == "temporal":
            profile["temporal"] = self._temporal_profile(conn, name, dtype, stats, decision, sample)
        if decision.semantic_type == "metric" and decision.metric is not None:
            profile["metric"] = decision.metric
            if stats.numeric is not None:
                profile["numeric"] = stats.numeric
        if decision.semantic_type == "categorical":
            profile["categorical"] = {
                "values": stats.enum_values,
                "truncated": stats.enum_truncated,
                "cardinality": stats.distinct_count,
            }

        return ColumnProfileData(
            table_name=table.name,
            position=position,
            column_name=name,
            semantic_type=decision.semantic_type,
            dtype=dtype,
            confidence=round(sample.confidence, 4),
            profile=profile,
        )

    # ------------------------------------------------------------------
    # 基础统计
    # ------------------------------------------------------------------
    def _collect_stats(self, conn: duckdb.DuckDBPyConnection, name: str, dtype: DType) -> _RawStats:
        q = quote_ident(name)
        extra: list[str] = []
        if dtype in ("int", "float"):
            extra = [f"min({q})", f"max({q})"]
        elif dtype == "string":
            extra = [f"avg(length({q}))"]
        elif dtype == "bool":
            extra = [f"count(*) FILTER (WHERE {q})"]

        row = conn.execute(
            f"""
            SELECT count(*) AS total,
                   count({q}) AS non_null,
                   count(DISTINCT {q}) AS distinct_count
                   {"," if extra else ""} {", ".join(extra)}
            FROM __sample
            """
        ).fetchone()
        assert row is not None
        total, non_null, distinct_count = int(row[0]), int(row[1]), int(row[2])
        stats = _RawStats(total=total, non_null=non_null, distinct_count=distinct_count)
        extra_values = row[3:]
        if dtype in ("int", "float"):
            stats.min_raw = extra_values[0] if len(extra_values) > 0 else None
            stats.max_raw = extra_values[1] if len(extra_values) > 1 else None
            if stats.non_null:
                stats.numeric = self._numeric_stats(conn, q)
        elif dtype == "string":
            stats.avg_length = (
                float(extra_values[0]) if extra_values and extra_values[0] is not None else None
            )
            if stats.non_null:
                stats.enum_values, stats.enum_truncated = self._enum_values(conn, q)
        elif dtype == "bool":
            true_count = int(extra_values[0] or 0) if extra_values else 0
            stats.enum_values = [
                {"value": "true", "count": true_count},
                {"value": "false", "count": non_null - true_count},
            ]

        stats.sample_values = [
            str(value)
            for (value,) in conn.execute(
                f"SELECT CAST({q} AS VARCHAR) FROM __sample WHERE {q} IS NOT NULL LIMIT 3"
            ).fetchall()
        ]
        return stats

    def _numeric_stats(self, conn: duckdb.DuckDBPyConnection, q: str) -> dict[str, Any]:
        row = conn.execute(
            f"""
            SELECT avg({q}), stddev_samp({q}), min({q}), max({q}),
                   quantile_cont({q}, 0.25), quantile_cont({q}, 0.5),
                   quantile_cont({q}, 0.75), quantile_cont({q}, 0.95),
                   count(*) FILTER (WHERE {q} < 0),
                   count(*) FILTER (WHERE {q} = 0),
                   count({q})
            FROM __sample
            """
        ).fetchone()
        if row is None or not row[10]:
            return {}
        outliers = conn.execute(
            f"""
            WITH bounds AS (
                SELECT quantile_cont({q}, 0.25) AS q1, quantile_cont({q}, 0.75) AS q3
                FROM __sample
            )
            SELECT count(*) FILTER (
                WHERE {q} < q1 - 1.5 * (q3 - q1) OR {q} > q3 + 1.5 * (q3 - q1)
            )
            FROM __sample, bounds
            """
        ).fetchone()
        outlier_count = int(outliers[0]) if outliers else 0
        non_null = int(row[10])
        negatives = int(row[8] or 0)
        return {
            "min": _round_number(row[2]),
            "max": _round_number(row[3]),
            "mean": _round_number(row[0]),
            "std": _round_number(row[1]),
            "p25": _round_number(row[4]),
            "p50": _round_number(row[5]),
            "p75": _round_number(row[6]),
            "p95": _round_number(row[7]),
            "negative_rate": round(negatives / non_null, 6),
            "zero_count": int(row[9] or 0),
            "outlier_count": outlier_count,
        }

    def _enum_values(
        self, conn: duckdb.DuckDBPyConnection, q: str
    ) -> tuple[list[dict[str, Any]], bool]:
        limit = self.settings.enum_value_limit
        rows = conn.execute(
            f"""
            SELECT CAST({q} AS VARCHAR) AS value, count(*) AS cnt
            FROM __sample
            WHERE {q} IS NOT NULL
            GROUP BY {q}
            ORDER BY cnt DESC, value ASC
            LIMIT {limit + 1}
            """
        ).fetchall()
        truncated = len(rows) > limit
        values = [{"value": value, "count": int(count)} for value, count in rows[:limit]]
        return values, truncated

    # ------------------------------------------------------------------
    # 时间画像
    # ------------------------------------------------------------------
    def _temporal_profile(
        self,
        conn: duckdb.DuckDBPyConnection,
        name: str,
        dtype: DType,
        stats: _RawStats,
        decision: SemanticDecision,
        sample: _TableSample,
    ) -> dict[str, Any]:
        label = decision.temporal_format or "datetime"
        pattern = decision.date_pattern
        base_granularity = (
            pattern.granularity if pattern else ("year" if label == "YYYY" else "day")
        )
        if label == "YYYYMM":
            base_granularity = "month"

        distinct_values = self._distinct_values(conn, name)
        parsed: list[datetime] = []
        if distinct_values is not None:
            parsed = [
                value
                for value in self._parse_temporal_values(distinct_values, dtype, label, pattern)
                if value
            ]
            if parsed:
                granularity = derive_granularity(parsed, base_granularity)  # type: ignore[arg-type]
                periods = {truncate_period(value, granularity) for value in parsed}
                return {
                    "format": label,
                    "granularity": granularity,
                    "min": _format_temporal(min(parsed), granularity),
                    "max": _format_temporal(max(parsed), granularity),
                    "period_count": len(periods),
                    "sampled": sample.strategy != "full",
                    "estimated": False,
                }

        # 高基数：交给 DuckDB 做聚合；失败时退回抽样估计
        sql_result = self._temporal_sql_stats(conn, name, dtype, label, pattern, base_granularity)
        if sql_result is not None:
            min_value, max_value, period_count = sql_result
            return {
                "format": label,
                "granularity": base_granularity,
                "min": min_value,
                "max": max_value,
                "period_count": period_count,
                "sampled": True,
                "estimated": True,
            }

        # 最后的兜底：用已取到的样本值估计
        fallback_values = distinct_values or []
        parsed = [
            value
            for value in self._parse_temporal_values(fallback_values, dtype, label, pattern)
            if value
        ]
        if not parsed:
            return {
                "format": label,
                "granularity": base_granularity,
                "min": None,
                "max": None,
                "period_count": 0,
                "sampled": True,
                "estimated": True,
            }
        granularity = derive_granularity(parsed, base_granularity)  # type: ignore[arg-type]
        periods = {truncate_period(value, granularity) for value in parsed}
        return {
            "format": label,
            "granularity": granularity,
            "min": _format_temporal(min(parsed), granularity),
            "max": _format_temporal(max(parsed), granularity),
            "period_count": len(periods),
            "sampled": True,
            "estimated": True,
        }

    def _distinct_values(self, conn: duckdb.DuckDBPyConnection, name: str) -> list[Any] | None:
        q = quote_ident(name)
        rows = conn.execute(
            f"""
            SELECT DISTINCT {q} FROM __sample
            WHERE {q} IS NOT NULL
            LIMIT {_TEMPORAL_DISTINCT_LIMIT + 1}
            """
        ).fetchall()
        if len(rows) > _TEMPORAL_DISTINCT_LIMIT:
            return None
        return [row[0] for row in rows]

    def _parse_temporal_values(
        self,
        values: list[Any],
        dtype: DType,
        label: str,
        pattern: DatePattern | None,
    ) -> list[datetime]:
        parsed: list[datetime] = []
        for value in values:
            if dtype == "datetime":
                if isinstance(value, datetime):
                    parsed.append(value)
                elif isinstance(value, date):
                    parsed.append(datetime(value.year, value.month, value.day))
                elif isinstance(value, str):
                    try:
                        parsed.append(datetime.fromisoformat(value))
                    except ValueError:
                        continue
            elif label == "excel_serial":
                converted = excel_serial_to_datetime(float(value))
                if converted is not None:
                    parsed.append(converted)
            elif label == "YYYY":
                try:
                    parsed.append(datetime(int(value), 1, 1))
                except (TypeError, ValueError):
                    continue
            elif label == "YYYYMM":
                try:
                    text = str(int(value))
                    parsed.append(datetime.strptime(text, "%Y%m"))
                except (TypeError, ValueError):
                    continue
            elif label == "YYYYMMDD":
                try:
                    parsed.append(datetime.strptime(str(int(value)), "%Y%m%d"))
                except (TypeError, ValueError):
                    continue
            elif pattern is not None:
                text = str(value).strip()
                converted = try_parse_pattern(text, pattern)
                if converted is not None:
                    parsed.append(converted)
            elif isinstance(value, str):
                try:
                    parsed.append(datetime.fromisoformat(value))
                except ValueError:
                    continue
        return parsed

    def _temporal_sql_stats(
        self,
        conn: duckdb.DuckDBPyConnection,
        name: str,
        dtype: DType,
        label: str,
        pattern: DatePattern | None,
        granularity: str,
    ) -> tuple[str, str, int] | None:
        q = quote_ident(name)
        if dtype == "datetime":
            expr = q
        elif label == "excel_serial":
            expr = f"CAST(DATE '1899-12-30' + CAST({q} AS INTEGER) AS TIMESTAMP)"
        elif label == "YYYY":
            expr = f"CAST(make_date(CAST({q} AS INTEGER), 1, 1) AS TIMESTAMP)"
        elif label == "YYYYMM":
            expr = f"try_strptime(CAST({q} AS VARCHAR), '%Y%m')"
        elif label == "YYYYMMDD":
            expr = f"try_strptime(CAST({q} AS VARCHAR), '%Y%m%d')"
        elif pattern is not None and pattern.key == "ISO_DATETIME":
            expr = f"try_cast({q} AS TIMESTAMP)"
        elif pattern is not None and pattern.strptime:
            expr = f"try_strptime(CAST({q} AS VARCHAR), {quote_literal(pattern.strptime)})"
        else:
            return None
        try:
            row = conn.execute(
                f"""
                SELECT min({expr}), max({expr}),
                       count(DISTINCT date_trunc('{granularity}', {expr}))
                FROM __sample
                WHERE {expr} IS NOT NULL
                """
            ).fetchone()
        except duckdb.Error:
            return None
        if row is None or row[0] is None or row[1] is None:
            return None
        min_value, max_value = _as_datetime(row[0]), _as_datetime(row[1])
        if min_value is None or max_value is None:
            return None
        return (
            _format_temporal(min_value, granularity),
            _format_temporal(max_value, granularity),
            int(row[2] or 0),
        )

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _detect_string_values(self, conn: duckdb.DuckDBPyConnection, name: str) -> list[str]:
        q = quote_ident(name)
        rows = conn.execute(
            f"""
            SELECT DISTINCT CAST({q} AS VARCHAR) FROM __sample
            WHERE {q} IS NOT NULL
            LIMIT {_SAMPLE_DETECT_LIMIT}
            """
        ).fetchall()
        return [str(row[0]) for row in rows if row[0] is not None]

    def _detect_numeric_values(
        self, conn: duckdb.DuckDBPyConnection, name: str
    ) -> list[float | int]:
        q = quote_ident(name)
        rows = conn.execute(
            f"""
            SELECT {q} FROM __sample
            WHERE {q} IS NOT NULL
            LIMIT {_SAMPLE_DETECT_LIMIT}
            """
        ).fetchall()
        return [row[0] for row in rows if row[0] is not None]

    @staticmethod
    def _as_number(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        return None


def _round_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), 6)
    except (TypeError, ValueError):
        return None


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    return None


def _format_temporal(value: datetime, granularity: str) -> str:
    if granularity == "year":
        return f"{value.year:04d}"
    if granularity == "month":
        return f"{value.year:04d}-{value.month:02d}"
    if value.hour or value.minute or value.second:
        return value.isoformat(sep=" ")
    return value.date().isoformat()


__all__ = ["Profiler", "duckdb_type_to_dtype", "quote_ident", "quote_literal"]
