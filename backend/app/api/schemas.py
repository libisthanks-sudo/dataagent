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


class SessionCreateRequest(BaseModel):
    dataset_id: str = Field(min_length=1, max_length=36)
    title: str | None = Field(default=None, max_length=200)


class SessionUpdateRequest(BaseModel):
    preview_enabled: bool | None = None


class SessionMessageOut(BaseModel):
    id: str
    role: str
    content: str
    plan_id: str | None = None
    created_at: str


class SessionOut(BaseModel):
    id: str
    dataset_id: str
    dataset_version: int
    title: str
    preview_enabled: bool
    created_at: str
    updated_at: str


class SessionDetailOut(SessionOut):
    messages: list[SessionMessageOut] = Field(default_factory=list)


class PlanStepOut(BaseModel):
    id: str
    type: str
    summary: str = ""
    sql: str | None = None


class PlanOut(BaseModel):
    id: str
    status: str
    table: str | None = None
    intent: str = "query"
    rationale: str | None = None
    degraded: bool = False
    notes: list[str] = Field(default_factory=list)
    steps: list[PlanStepOut] = Field(default_factory=list)


class MessageCreateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class MessageCreatedOut(BaseModel):
    message_id: str
    plan: PlanOut | None = None
    job_id: str | None = None
    degraded: bool = False
    notes: list[str] = Field(default_factory=list)
    # SSE 起点：客户端接入事件流时传 last_event_id=stream_from，避免重放历史事件
    stream_from: int | None = None


class PlanConfirmRequest(BaseModel):
    approved: bool
    steps: list[dict[str, Any]] | None = None


class PlanConfirmOut(BaseModel):
    status: str
    plan_id: str
    job_id: str | None = None
    stream_from: int | None = None


class TraceOut(BaseModel):
    session_id: str
    dataset_version: int
    items: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# P2：引导式模板 / 导出 / 分享
# ---------------------------------------------------------------------------


class CapabilitiesOut(BaseModel):
    llm_configured: bool
    llm_available: bool
    mode: str
    retry_after_seconds: int = 0
    last_error: str | None = None
    # P3 加固：熔断状态、估算 token 用量、结果缓存命中统计（只增不改）
    llm_state: str = "closed"
    usage: dict[str, int] = Field(default_factory=dict)
    result_cache: dict[str, int] = Field(default_factory=dict)


class GuidedTemplateOut(BaseModel):
    id: str
    kind: str
    title: str
    question: str
    description: str


class TemplatesOut(CapabilitiesOut):
    templates: list[GuidedTemplateOut] = Field(default_factory=list)


class TemplateRunOut(MessageCreatedOut):
    template_id: str
    mode: str | None = None


class ExportRequest(BaseModel):
    format: str = Field(default="xlsx", pattern="^(xlsx|png)$")
    step_id: str | None = Field(default=None, max_length=64)


class ShareCreateOut(BaseModel):
    token: str
    url: str
    created_at: str
    dataset_version: int


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody
