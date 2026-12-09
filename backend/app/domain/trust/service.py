"""Trust 可信层：推导轨迹持久化、回放、预览策略（架构文档 2.7）。

两层可审计：计划 JSON（人读得懂的中文步骤）+ 编译 SQL（技术细节）。
轨迹只存聚合结果摘要（≤50 行 × ≤10 列），不存原始数据行。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.domain.interfaces import ExecutionStepResult, TrustService
from app.models.entities import ChatSession, TraceEntry


def _utc_iso(value: datetime | None) -> str:
    if value is None:
        return ""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


class TrustServiceImpl(TrustService):
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory

    # ------------------------------------------------------------------
    # 轨迹
    # ------------------------------------------------------------------
    def record_trace(self, step_result: ExecutionStepResult) -> None:
        """兼容 P0 接口锚点：单步结果脱离会话时不做持久化。"""  # pragma: no cover

    def record_step(
        self,
        *,
        session_id: str,
        plan_id: str,
        dataset_version: int,
        sequence: int,
        step: Mapping[str, Any],
        result: ExecutionStepResult,
        cached: bool = False,
    ) -> None:
        summary = str(step.get("summary") or step.get("type") or "")
        with self.session_factory() as session:  # type: Session
            session.add(
                TraceEntry(
                    session_id=session_id,
                    plan_id=plan_id,
                    step_id=result.step_id,
                    sequence=sequence,
                    step_type=result.step_type or str(step.get("type") or ""),
                    summary=summary,
                    plan_step=dict(step),
                    sql=result.sql,
                    dataset_version=dataset_version,
                    input_summary={"table": step.get("table")},
                    output_summary={
                        "columns": list(result.columns),
                        "rows": result.rows,
                        "truncated": result.truncated,
                        "total_rows": result.total_rows or result.row_count,
                        "aggregates": dict(result.aggregates),
                    },
                    row_count=result.row_count,
                    duration_ms=result.duration_ms,
                    status=result.status,
                    error=result.error,
                    cached=cached,
                )
            )
            session.commit()

    def replay(self, session_id: str, step_ids: list[str]) -> list[ExecutionStepResult]:
        """按已存轨迹重放结果（结果确定：计划 + 数据集版本锁定）。"""
        with self.session_factory() as session:  # type: Session
            query = (
                select(TraceEntry)
                .where(TraceEntry.session_id == session_id)
                .order_by(TraceEntry.sequence)
            )
            if step_ids:
                query = query.where(TraceEntry.step_id.in_(step_ids))
            entries = session.scalars(query).all()
        results: list[ExecutionStepResult] = []
        for entry in entries:
            output = entry.output_summary or {}
            results.append(
                ExecutionStepResult(
                    step_id=entry.step_id,
                    sql=entry.sql,
                    rows=list(output.get("rows") or []),
                    row_count=entry.row_count,
                    truncated=bool(output.get("truncated")),
                    duration_ms=entry.duration_ms,
                    columns=list(output.get("columns") or []),
                    status=entry.status,
                    error=entry.error,
                    step_type=entry.step_type,
                    total_rows=int(output.get("total_rows") or entry.row_count or 0),
                    aggregates={
                        str(key): float(value)
                        for key, value in (output.get("aggregates") or {}).items()
                        if isinstance(value, (int, float)) and not isinstance(value, bool)
                    },
                )
            )
        return results

    def list_trace(self, session_id: str) -> list[dict[str, Any]]:
        with self.session_factory() as session:  # type: Session
            entries = session.scalars(
                select(TraceEntry)
                .where(TraceEntry.session_id == session_id)
                .order_by(TraceEntry.sequence, TraceEntry.created_at)
            ).all()
        return [
            {
                "step_id": entry.step_id,
                "sequence": entry.sequence,
                "step_type": entry.step_type,
                "summary": entry.summary,
                "plan_step": entry.plan_step,
                "sql": entry.sql,
                "dataset_version": entry.dataset_version,
                "input_summary": entry.input_summary,
                "output_summary": entry.output_summary,
                "row_count": entry.row_count,
                "duration_ms": entry.duration_ms,
                "status": entry.status,
                "error": entry.error,
                "cached": entry.cached,
                "created_at": _utc_iso(entry.created_at),
            }
            for entry in entries
        ]

    # ------------------------------------------------------------------
    # 预览策略
    # ------------------------------------------------------------------
    def preview_policy(self, session_id: str, plan: Mapping[str, Any]) -> bool:
        """会话级开关默认开启；洞察类计划强制预览一次（架构文档 2.7）。"""
        intent = str(plan.get("intent") or "query")
        if intent in {"anomaly", "attribution"}:
            return True
        with self.session_factory() as session:  # type: Session
            chat = session.get(ChatSession, session_id)
            if chat is None:
                return True
            return bool(chat.preview_enabled)


__all__ = ["TrustServiceImpl"]
