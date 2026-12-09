"""DuckDB 执行器：按请求开合内存库 + 挂载 Parquet 快照。

- 每个请求一个连接，请求结束释放（无状态、天然并发安全，架构文档 2.8）；
- 单步骤超时默认 30s：触发 ``conn.interrupt()`` 中止该步，返回已完成步骤的
  部分结果，由编排层给出明确降级提示（架构文档 2.9）；
- 结果规整：行 ≤ 50、列 ≤ 10，数值保留有效位；异动/归因聚合行不截断
  （它们不含原始明细，但截断会丢失最新周期/破坏可加性）；原始数据行不进入
  LLM 上下文。截断结果额外给出真实 ``total_rows`` 与数值列 SQL 合计。
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal
from typing import Any

import duckdb

from app.config import Settings
from app.domain.execution.sql import quote_ident, quote_literal
from app.domain.interfaces import DatasetArtifact, ExecutionStepResult

# 聚合类步骤的每一行都是汇总结果（不含原始明细）：异动序列需要完整历史才
# 能定位最新周期，归因成员受 dimensions × top_k 约束（≤ 8×51 行）——
# 两者都不走 50 行展示上限，避免截断最新周期/丢掉成员破坏可加性。
_UNTRUNCATED_STEP_TYPES = {"anomaly_detect", "attribute"}

# 会被截断、且需要 SQL 侧合计以便结论对账的聚合/整形步骤。
# sort/top_n/limit 只是对聚合结果重排/限行，SQL 侧合计与上游一致。
_AGGREGATE_STEP_TYPES = {"group_agg", "drilldown", "sort", "top_n", "limit"}


class DuckDBExecutor:
    """编译 SQL 的执行器（单请求单连接）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def execute(
        self,
        sqls: list[str],
        dataset: DatasetArtifact,
        *,
        step_ids: list[str] | None = None,
        step_types: list[str] | None = None,
        on_step_start: Callable[[int, str], None] | None = None,
        on_step_done: Callable[[ExecutionStepResult], None] | None = None,
    ) -> list[ExecutionStepResult]:
        connection = duckdb.connect()
        results: list[ExecutionStepResult] = []
        try:
            connection.execute("SET TimeZone='UTC'")
            for table in dataset.tables:
                view = quote_ident(table.internal_name)
                parquet = quote_literal(str(table.parquet_path))
                connection.execute(
                    f"CREATE OR REPLACE VIEW {view} AS SELECT * FROM read_parquet({parquet})"
                )

            for index, sql in enumerate(sqls):
                step_id = _list_value(step_ids, index, f"step_{index + 1}")
                step_type = _list_value(step_types, index, "")
                if on_step_start is not None:
                    on_step_start(index, step_id)
                result = self._run_step(connection, sql, step_id, step_type)
                results.append(result)
                if on_step_done is not None:
                    on_step_done(result)
                if result.status in {"failed", "timeout"}:
                    # 上游失败：后续步骤无输入可言，明确标记 skipped（不静默）
                    for skipped_index in range(index + 1, len(sqls)):
                        skipped_id = _list_value(
                            step_ids, skipped_index, f"step_{skipped_index + 1}"
                        )
                        skipped = ExecutionStepResult(
                            step_id=skipped_id,
                            sql=sqls[skipped_index],
                            rows=[],
                            row_count=0,
                            truncated=False,
                            duration_ms=0,
                            status="skipped",
                            error="上游步骤未成功，本步骤已跳过",
                            step_type=_list_value(step_types, skipped_index, ""),
                        )
                        results.append(skipped)
                        if on_step_done is not None:
                            on_step_done(skipped)
                    break
        finally:
            connection.close()
        return results

    # ------------------------------------------------------------------
    # 单步执行
    # ------------------------------------------------------------------
    def _run_step(
        self,
        connection: duckdb.DuckDBPyConnection,
        sql: str,
        step_id: str,
        step_type: str,
    ) -> ExecutionStepResult:
        started = time.perf_counter()
        timer = threading.Timer(self.settings.step_timeout_seconds, connection.interrupt)
        timer.daemon = True
        timer.start()
        # export 步骤是 S2 取数：允许取到 export_max_rows（默认 5 万）与 30 列；
        # 异动/归因聚合行不含原始明细，不按展示上限截断；其余步骤仍按
        # 「≤50 行 × ≤10 列」规整，原始数据行不进入上下文。
        if step_type == "export":
            row_limit: int | None = self.settings.export_max_rows
        elif step_type in _UNTRUNCATED_STEP_TYPES:
            row_limit = None
        else:
            row_limit = self.settings.result_max_rows
        column_limit = 30 if step_type == "export" else self.settings.result_max_columns
        try:
            if row_limit is None:
                cursor = connection.execute(sql)
            else:
                cursor = connection.execute(
                    f"SELECT * FROM (\n{sql}\n) AS __result LIMIT {row_limit + 1}"
                )
            description = cursor.description or []
            columns = [str(item[0]) for item in description]
            rows = cursor.fetchall()
            row_truncated = row_limit is not None and len(rows) > row_limit
            kept_columns = columns[:column_limit]
            column_truncated = len(columns) > len(kept_columns)
            truncated = row_truncated or column_truncated
            kept_rows = rows[:row_limit] if row_limit is not None else rows
            decimals = self.settings.result_float_decimals
            records = [
                {
                    column: _normalize_value(row[index], decimals)
                    for index, column in enumerate(kept_columns)
                }
                for row in kept_rows
            ]
            total_rows = len(rows)
            if row_truncated:
                counted = _count_rows(connection, sql)
                if counted is not None and counted >= len(rows):
                    total_rows = counted
            aggregates: dict[str, float] = {}
            if row_truncated and step_type in _AGGREGATE_STEP_TYPES:
                aggregates = _numeric_totals(connection, sql, description, decimals)
            return ExecutionStepResult(
                step_id=step_id,
                sql=sql,
                rows=records,
                row_count=total_rows,
                truncated=truncated,
                duration_ms=int((time.perf_counter() - started) * 1000),
                columns=kept_columns,
                status="succeeded",
                step_type=step_type,
                total_rows=total_rows,
                aggregates=aggregates,
            )
        except Exception as exc:  # duckdb.Error / InterruptException / 其他运行时错误
            duration_ms = int((time.perf_counter() - started) * 1000)
            timed_out = _is_interrupt(exc)
            return ExecutionStepResult(
                step_id=step_id,
                sql=sql,
                rows=[],
                row_count=0,
                truncated=False,
                duration_ms=duration_ms,
                status="timeout" if timed_out else "failed",
                error=(
                    f"步骤执行超时（>{self.settings.step_timeout_seconds:.0f}s），已中止"
                    if timed_out
                    else f"步骤执行失败：{exc}"
                ),
                step_type=step_type,
            )
        finally:
            timer.cancel()


def _count_rows(connection: duckdb.DuckDBPyConnection, sql: str) -> int | None:
    """结果集真实行数：仅在展示层截断时额外执行一次 COUNT(*)。

    失败（超时/中断）不阻断主结果返回，由调用方回退到已取行数。
    """
    try:
        row = connection.execute(f"SELECT COUNT(*) FROM (\n{sql}\n) AS __count").fetchone()
    except Exception:  # 冗余查询失败不影响主结果
        return None
    if row is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):  # pragma: no cover - COUNT(*) 必然可转 int
        return None


def _numeric_totals(
    connection: duckdb.DuckDBPyConnection,
    sql: str,
    description: list[Any],
    decimals: int,
) -> dict[str, float]:
    """SQL 侧计算数值列合计（截断后仍能与真实总额对账）。

    只对 DB-API 判定为 NUMBER 的列求和；任何失败都回退为空字典，
    展示层再退化为「仅展示行求和」并明确提示。
    """
    numeric = [str(item[0]) for item in description if len(item) > 1 and _is_numeric_type(item[1])]
    if not numeric:
        return {}
    selection = ", ".join(
        f"SUM({quote_ident(column)}) AS {quote_ident(column)}" for column in numeric
    )
    try:
        row = connection.execute(f"SELECT {selection} FROM (\n{sql}\n) AS __agg").fetchone()
    except Exception:  # 冗余聚合失败不影响主结果
        return {}
    if row is None:
        return {}
    totals: dict[str, float] = {}
    for column, value in zip(numeric, row, strict=False):
        if value is None:
            continue
        try:
            totals[column] = round(float(value), decimals)
        except (TypeError, ValueError):  # pragma: no cover - SUM 结果必然可转 float
            continue
    return totals


def _is_numeric_type(type_code: Any) -> bool:
    """DB-API 类型码是否为数值（DuckDB NUMBER 覆盖整数/浮点/DECIMAL）。"""
    try:
        return type_code == duckdb.NUMBER
    except Exception:  # pragma: no cover - 类型码实现差异兜底
        return False


def _is_interrupt(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    if "interrupt" in name:
        return True
    try:  # duckdb 的 InterruptException 可能以不同别名导出
        return isinstance(exc, duckdb.InterruptException)  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - 版本差异兜底
        return "interrupt" in str(exc).lower()


def _normalize_value(value: Any, decimals: int = 6) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, decimals)
    if isinstance(value, Decimal):
        converted = float(value)
        return round(converted, decimals) if math.isfinite(converted) else None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dt_time):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item, decimals) for item in value]
    if isinstance(value, dict):
        return {str(key): _normalize_value(item, decimals) for key, item in value.items()}
    return value


def _list_value(values: list[str] | None, index: int, default: str) -> str:
    if values is not None and index < len(values):
        return values[index]
    return default


__all__ = ["DuckDBExecutor"]
