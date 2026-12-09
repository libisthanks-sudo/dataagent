"""StorageService 的本地磁盘实现。

目录约定（``{root}`` 由配置指定）::

    {root}/datasets/{dataset_id}/original.xlsx
    {root}/datasets/{dataset_id}/tables/table_1.parquet

上传文件先写入 ``{root}/uploads/``，解析成功后才归位到数据集目录，
失败即删除，避免残留半成品。
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import BinaryIO

from app.domain.interfaces import StoredFile
from app.errors import PayloadTooLargeError

_UPLOAD_CHUNK = 1024 * 1024


class LocalStorage:
    """基于本地磁盘卷的 StorageService 实现。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.datasets_root = self.root / "datasets"
        self.uploads_root = self.root / "uploads"
        self.datasets_root.mkdir(parents=True, exist_ok=True)
        self.uploads_root.mkdir(parents=True, exist_ok=True)

    # -- 上传 ---------------------------------------------------------------
    def save_upload(self, source: BinaryIO, *, suffix: str, max_bytes: int) -> StoredFile:
        """流式保存上传文件并强制大小上限。

        :raises PayloadTooLargeError: 超过 ``max_bytes``（半成品文件会被删除）。
        """
        safe_suffix = suffix.lower() if suffix.startswith(".") else f".{suffix.lower()}"
        target = self.uploads_root / f"{uuid.uuid4().hex}{safe_suffix}"
        size = 0
        try:
            with target.open("wb") as fh:
                while chunk := source.read(_UPLOAD_CHUNK):
                    size += len(chunk)
                    if size > max_bytes:
                        raise PayloadTooLargeError(
                            f"文件超过上限（{max_bytes // (1024 * 1024)}MB）",
                            details={"max_bytes": max_bytes},
                        )
                    fh.write(chunk)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        if size == 0:
            target.unlink(missing_ok=True)
            raise ValueError("上传文件为空")
        return StoredFile(path=target, relative_path=self.relative(target), size_bytes=size)

    # -- 数据集目录 ---------------------------------------------------------
    def dataset_dir(self, dataset_id: str) -> Path:
        path = self.datasets_root / self._assert_safe_id(dataset_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def tables_dir(self, dataset_id: str) -> Path:
        path = self.dataset_dir(dataset_id) / "tables"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def parquet_path(self, dataset_id: str, table_key: str) -> Path:
        return self.tables_dir(dataset_id) / f"{self._assert_safe_id(table_key)}.parquet"

    def store_original(self, dataset_id: str, source_path: Path, suffix: str) -> Path:
        """把上传的临时文件移动到数据集目录，保留原始文件供审计/导出。"""
        target = self.dataset_dir(dataset_id) / f"original{suffix}"
        shutil.move(str(source_path), target)
        return target

    # -- 路径工具 -----------------------------------------------------------
    def relative(self, path: Path) -> str:
        return str(Path(path).resolve().relative_to(self.root))

    def resolve(self, relative_path: str) -> Path:
        candidate = (self.root / relative_path).resolve()
        if self.root not in candidate.parents and candidate != self.root:
            raise ValueError("非法存储路径")
        return candidate

    # -- 清理 ---------------------------------------------------------------
    def delete_dataset(self, dataset_id: str) -> None:
        shutil.rmtree(self.datasets_root / self._assert_safe_id(dataset_id), ignore_errors=True)

    def delete_file(self, path: Path) -> None:
        Path(path).unlink(missing_ok=True)

    @staticmethod
    def _assert_safe_id(value: str) -> str:
        """数据集 ID / 表键只允许字母数字、下划线和短横，杜绝路径穿越。"""
        if not value or not all(ch.isalnum() or ch in "-_" for ch in value):
            raise ValueError("非法存储标识")
        return value
