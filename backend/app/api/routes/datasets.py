"""数据集路由：上传 → 解析 → 画像；列表 / 详情 / 画像 / 删除。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import CurrentUser, DatasetDep, DbSession, Platform
from app.api.presenters import dataset_dict, profile_dict
from app.api.schemas import DatasetListOut, DatasetOut, DatasetUploadOut, ProfileOut
from app.domain.interfaces import DatasetSource, IngestionResult
from app.errors import BadRequestError, UnsupportedMediaTypeError
from app.models.entities import ColumnProfile, Dataset, DatasetTable

router = APIRouter(prefix="/datasets", tags=["datasets"])

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")


def _safe_filename(filename: str | None) -> str:
    text = (filename or "upload").replace("\\", "/").split("/")[-1].strip()
    text = _CONTROL_CHARS.sub("", text)
    return text[:255] or "upload"


@router.post(
    "",
    response_model=DatasetUploadOut,
    status_code=201,
    summary="上传 Excel/CSV，解析并生成列画像",
)
def upload_dataset(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    file: Annotated[UploadFile, File(description="xlsx 或 csv 文件（≤50MB）")],
    name: Annotated[str | None, Form(description="数据集展示名；缺省取文件名")] = None,
) -> dict[str, Any]:
    settings = request.app.state.settings
    storage = request.app.state.storage
    ingestion = request.app.state.ingestion

    original_filename = _safe_filename(file.filename)
    suffix = Path(original_filename).suffix.lower()
    if suffix not in settings.allowed_extensions:
        raise UnsupportedMediaTypeError(
            f"不支持的文件类型，仅支持 {', '.join(settings.allowed_extensions)}",
            details={"filename": original_filename},
        )
    file_type = suffix.lstrip(".")

    try:
        stored = storage.save_upload(file.file, suffix=suffix, max_bytes=settings.max_upload_bytes)
    except ValueError as exc:  # 空文件
        raise BadRequestError("上传文件为空") from exc
    finally:
        file.file.close()

    dataset_name = (name or "").strip() or Path(original_filename).stem or "未命名数据集"
    dataset_name = dataset_name[:200]

    source = DatasetSource(
        owner_id=user.id,
        name=dataset_name,
        original_filename=original_filename,
        file_type=file_type,
        upload_path=stored.path,
    )
    try:
        result = ingestion.build_dataset(source)
    except Exception:
        storage.delete_file(stored.path)
        raise

    try:
        dataset = _persist_ingestion(session, user.id, source, stored.size_bytes, result, storage)
    except Exception:
        session.rollback()
        storage.delete_dataset(result.dataset.dataset_id)
        raise

    request.app.state.platform.audit(
        user_id=user.id,
        action="dataset.upload",
        resource_type="dataset",
        resource_id=dataset.id,
        summary={
            "filename": original_filename,
            "file_type": file_type,
            "size_bytes": stored.size_bytes,
            "row_count": dataset.row_count,
            "table_count": dataset.table_count,
        },
    )
    return {"dataset": dataset_dict(dataset), "profile": profile_dict(dataset, session)}


def _persist_ingestion(
    session: Session,
    user_id: str,
    source: Any,
    size_bytes: int,
    result: IngestionResult,
    storage: Any,
) -> Dataset:
    dataset_id = result.dataset.dataset_id
    dataset = Dataset(
        id=dataset_id,
        owner_id=user_id,
        name=source.name,
        original_filename=source.original_filename,
        file_type=source.file_type,
        size_bytes=size_bytes,
        version=result.dataset.version,
        status="ready",
        storage_dir=storage.relative(storage.dataset_dir(dataset_id)),
        snapshot_dir=storage.relative(storage.tables_dir(dataset_id)),
        row_count=sum(table.row_count for table in result.dataset.tables),
        table_count=len(result.dataset.tables),
        parse_report=result.parse_report,
    )
    session.add(dataset)
    session.flush()

    profile_by_table = {profile.table_name: profile for profile in result.profiles}
    for artifact in result.dataset.tables:
        table_profile = profile_by_table.get(artifact.name)
        table = DatasetTable(
            dataset_id=dataset.id,
            position=artifact.position,
            name=artifact.name,
            internal_name=artifact.internal_name,
            row_count=artifact.row_count,
            column_count=len(artifact.columns),
            parquet_path=storage.relative(artifact.parquet_path),
            columns=artifact.columns,
            profile_sample=table_profile.sample if table_profile else {},
        )
        session.add(table)
        session.flush()
        if table_profile is None:
            continue
        for column in table_profile.columns:
            session.add(
                ColumnProfile(
                    dataset_id=dataset.id,
                    table_id=table.id,
                    position=column.position,
                    column_name=column.column_name,
                    semantic_type=column.semantic_type,
                    dtype=column.dtype,
                    confidence=column.confidence,
                    profile=column.profile,
                )
            )
    session.commit()
    return _load_dataset(session, dataset.id)


def _load_dataset(session: Session, dataset_id: str) -> Dataset:
    dataset = session.scalar(
        select(Dataset).where(Dataset.id == dataset_id).options(selectinload(Dataset.tables))
    )
    assert dataset is not None
    return dataset


@router.get("", response_model=DatasetListOut, summary="我的数据集列表")
def list_datasets(
    session: DbSession,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    condition = Dataset.owner_id == user.id
    total = int(session.scalar(select(func.count()).select_from(Dataset).where(condition)) or 0)
    datasets = session.scalars(
        select(Dataset)
        .where(condition)
        .options(selectinload(Dataset.tables))
        .order_by(Dataset.created_at.desc(), Dataset.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return {"items": [dataset_dict(dataset) for dataset in datasets], "total": total}


@router.get("/{dataset_id}", response_model=DatasetOut, summary="数据集详情")
def get_dataset_detail(dataset: DatasetDep) -> dict[str, Any]:
    return dataset_dict(dataset)


@router.get("/{dataset_id}/profile", response_model=ProfileOut, summary="列画像")
def get_dataset_profile(dataset: DatasetDep, session: DbSession) -> dict[str, Any]:
    return profile_dict(dataset, session)


@router.delete("/{dataset_id}", status_code=204, summary="删除数据集（仅 owner）")
def delete_dataset(
    dataset: DatasetDep,
    session: DbSession,
    user: CurrentUser,
    request: Request,
    platform: Platform,
) -> None:
    # 依赖已做 read 校验；写操作再次确认写权限（同一强制点）
    platform.check_access(user, owner_id=dataset.owner_id, dataset_id=dataset.id, mode="write")
    dataset_id = dataset.id
    dataset_name = dataset.name
    session.delete(dataset)
    session.commit()
    request.app.state.storage.delete_dataset(dataset_id)
    platform.audit(
        user_id=user.id,
        action="dataset.delete",
        resource_type="dataset",
        resource_id=dataset_id,
        summary={"name": dataset_name},
    )


__all__ = ["router"]
