"""ORM → API 响应字典的显式序列化（避免与 ORM 内部结构耦合）。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.interfaces import UserIdentity
from app.models.entities import ColumnProfile, Dataset, DatasetTable


def user_dict(user: UserIdentity) -> dict[str, str]:
    return {"id": user.id, "email": user.email, "display_name": user.display_name}


def utc_iso(value: datetime | None) -> str:
    if value is None:
        return ""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


def table_dict(table: DatasetTable) -> dict[str, Any]:
    return {
        "id": table.id,
        "name": table.name,
        "position": table.position,
        "row_count": table.row_count,
        "column_count": table.column_count,
        "columns": table.columns or [],
    }


def dataset_dict(dataset: Dataset) -> dict[str, Any]:
    report = dataset.parse_report or {}
    return {
        "id": dataset.id,
        "owner_id": dataset.owner_id,
        "name": dataset.name,
        "original_filename": dataset.original_filename,
        "file_type": dataset.file_type,
        "size_bytes": dataset.size_bytes,
        "version": dataset.version,
        "status": dataset.status,
        "row_count": dataset.row_count,
        "table_count": dataset.table_count,
        "created_at": utc_iso(dataset.created_at),
        "updated_at": utc_iso(dataset.updated_at),
        "tables": [table_dict(table) for table in dataset.tables],
        "parse_report": report,
        "warnings": list(report.get("warnings") or []),
    }


def profile_dict(dataset: Dataset, session: Session) -> dict[str, Any]:
    """从 column_profiles 表重建画像响应。"""
    profiles = session.scalars(
        select(ColumnProfile)
        .where(ColumnProfile.dataset_id == dataset.id)
        .order_by(ColumnProfile.table_id, ColumnProfile.position)
    ).all()
    grouped: dict[str, list[ColumnProfile]] = {}
    for profile in profiles:
        grouped.setdefault(profile.table_id, []).append(profile)

    tables: list[dict[str, Any]] = []
    for table in dataset.tables:
        columns = sorted(grouped.get(table.id, []), key=lambda item: item.position)
        tables.append(
            {
                "name": table.name,
                "row_count": table.row_count,
                "sample": table.profile_sample or {},
                "columns": [dict(column.profile) for column in columns],
            }
        )
    return {
        "dataset_id": dataset.id,
        "version": dataset.version,
        "generated_at": utc_iso(dataset.updated_at),
        "tables": tables,
    }
