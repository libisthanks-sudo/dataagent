"""REST 请求/响应模型（契约见 docs/api.md）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class UserOut(BaseModel):
    id: str
    email: str
    display_name: str


class TableOut(BaseModel):
    id: str
    name: str
    position: int
    row_count: int
    column_count: int
    columns: list[dict[str, Any]]


class DatasetOut(BaseModel):
    id: str
    owner_id: str
    name: str
    original_filename: str
    file_type: str
    size_bytes: int
    version: int
    status: str
    row_count: int
    table_count: int
    created_at: str
    updated_at: str
    tables: list[TableOut]
    parse_report: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class DatasetListOut(BaseModel):
    items: list[DatasetOut]
    total: int


class TableProfileOut(BaseModel):
    name: str
    row_count: int
    sample: dict[str, Any] = Field(default_factory=dict)
    columns: list[dict[str, Any]]


class ProfileOut(BaseModel):
    dataset_id: str
    version: int
    generated_at: str
    tables: list[TableProfileOut]


class DatasetUploadOut(BaseModel):
    dataset: DatasetOut
    profile: ProfileOut


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody
