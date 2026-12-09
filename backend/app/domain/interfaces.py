"""模块间接口锚点（架构文档 2.11）。

约束：各领域模块不得互相 import 实现，只依赖本文件中的接口与数据结构。
依赖方向：``api → orchestrator → {semantics, execution, insight, trust,
presentation, platform}``，``ingestion → semantics``（解析后触发画像）。

本文件只依赖标准库与共享异常，不依赖任何具体实现。
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal, Protocol

from app.errors import AccessDeniedError

# ---------------------------------------------------------------------------
# 通用枚举 / 基础类型
# ---------------------------------------------------------------------------

SemanticType = Literal["temporal", "categorical", "numeric", "metric", "text", "id"]
DType = Literal["int", "float", "string", "datetime", "bool"]
MetricKind = Literal["summable", "avg", "ratio"]
AccessMode = Literal["read", "write", "export", "share"]
DatasetStatus = Literal["processing", "ready", "failed"]


@dataclass(frozen=True, slots=True)
class UserIdentity:
    """认证后的用户身份（不含凭据）。"""

    id: str
    email: str
    display_name: str


@dataclass(frozen=True, slots=True)
class ColumnRef:
    """自然语言 → 列的解析结果。"""

    table: str
    column: str
    confidence: float
    matched_by: Literal["name", "synonym", "normalized", "fuzzy"]


@dataclass(frozen=True, slots=True)
class DatasetSource:
    """解析阶段的输入描述。"""

    owner_id: str
    name: str
    original_filename: str
    file_type: str  # xlsx / csv
    upload_path: Path


@dataclass(slots=True)
class TableArtifact:
    """一张已落盘的表（Parquet 快照）。"""

    position: int
    name: str  # 展示名（Sheet 名）
    internal_name: str  # DuckDB 表名 / parquet 文件名
    parquet_path: Path
    row_count: int
    columns: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class ParsedTableInfo:
    """``parse_file`` 的摘要输出。"""

    name: str
    row_count: int
    column_count: int
    skipped_rows: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DatasetArtifact:
    """Ingestion 产出的数据集工件（供 Semantics 画像）。"""

    dataset_id: str
    version: int
    tables: list[TableArtifact]


@dataclass(slots=True)
class IngestionResult:
    """``build_dataset`` 的完整结果（解析 + 落盘 + 画像）。"""

    dataset: DatasetArtifact
    parsed_tables: list[ParsedTableInfo]
    parse_report: dict[str, Any]
    profiles: list[TableProfileData] = field(default_factory=list)


@dataclass(slots=True)
class ColumnProfileData:
    """单列画像结果（持久化到 column_profiles）。"""

    table_name: str
    position: int
    column_name: str
    semantic_type: SemanticType
    dtype: DType
    confidence: float
    profile: dict[str, Any]


@dataclass(slots=True)
class TableProfileData:
    """单表画像（含采样元信息）。"""

    table_name: str
    row_count: int
    sample: dict[str, Any]
    columns: list[ColumnProfileData]


@dataclass(slots=True)
class ExecutionStepResult:
    """执行器单步结果（rows 可能被展示层截断，原始数据行不进入上下文）。

    ``row_count`` / ``total_rows`` 都是**截断前的真实行数**，与
    ``len(rows)``（实际展示行数）分离；``aggregates`` 是 SQL 侧对数值列的
    合计，供截断后的结论与证据表对账。
    """

    step_id: str
    sql: str
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool
    duration_ms: int
    columns: list[str] = field(default_factory=list)
    status: str = "succeeded"  # succeeded / failed / timeout / skipped
    error: str | None = None
    step_type: str = ""
    # 截断前真实行数（与 row_count 同义，显式命名便于展示层对账）
    total_rows: int = 0
    # SQL 聚合的数值列合计（仅聚合步骤、且结果被截断时计算）
    aggregates: dict[str, float] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Storage 文件存储
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredFile:
    path: Path
    relative_path: str
    size_bytes: int


class StorageService(Protocol):
    """文件存储抽象（本地磁盘实现；演进可换对象存储）。"""

    def save_upload(self, source: BinaryIO, *, suffix: str, max_bytes: int) -> StoredFile: ...

    def dataset_dir(self, dataset_id: str) -> Path: ...

    def parquet_path(self, dataset_id: str, table_key: str) -> Path: ...

    def relative(self, path: Path) -> str: ...

    def resolve(self, relative_path: str) -> Path: ...

    def delete_dataset(self, dataset_id: str) -> None: ...

    def delete_file(self, path: Path) -> None: ...


# ---------------------------------------------------------------------------
# Ingestion 接入
# ---------------------------------------------------------------------------


class IngestionService(Protocol):
    """文件上传校验 → 解析 → DuckDB 建表 → Parquet 快照 → 触发列画像。"""

    def parse_file(self, path: Path) -> list[ParsedTableInfo]: ...

    def build_dataset(self, source: DatasetSource) -> IngestionResult: ...


# ---------------------------------------------------------------------------
# Semantics 语义
# ---------------------------------------------------------------------------


class SemanticsService(Protocol):
    """列画像、同义词、自然语言 → 列解析。"""

    def profile(self, artifact: DatasetArtifact) -> list[TableProfileData]: ...

    def resolve_column(
        self, phrase: str, profiles: Iterable[Mapping[str, Any]]
    ) -> ColumnRef | None: ...


# ---------------------------------------------------------------------------
# Execution 执行（P1 实现，P0 仅保留接口）
# ---------------------------------------------------------------------------


class ExecutionService(Protocol):
    def validate(self, plan: Mapping[str, Any], profile: Mapping[str, Any]) -> None: ...

    def compile(self, plan: Mapping[str, Any], profile: Mapping[str, Any]) -> list[str]: ...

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
        """按顺序执行编译后的 SQL；单步骤超时即中止该步并返回已完成部分。"""
        ...


# ---------------------------------------------------------------------------
# Orchestrator 编排（P1 实现）
# ---------------------------------------------------------------------------


class OrchestratorService(Protocol):
    def on_user_message(self, session_id: str, text: str) -> AsyncIterable[dict[str, Any]]: ...

    def confirm_plan(self, session_id: str, plan_id: str, approved: bool) -> None: ...


# ---------------------------------------------------------------------------
# Insight 洞察（P2 实现）
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AttributionResult:
    """贡献度分解结果（结论文本 + 瀑布图 + 证据表的公共输入）。"""

    metric: str
    period: str
    total_delta: float
    contributors: list[dict[str, Any]]
    dimension_ranking: list[dict[str, Any]]
    notes: list[str] = field(default_factory=list)
    recommended_dimension: str | None = None
    period_count: int = 0
    metric_kind: str = "summable"
    # 过滤后周期数 < 2：无法构成时间对比，已降级为截面分析（不得当作变化贡献）
    degraded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "period": self.period,
            "total_delta": self.total_delta,
            "contributors": self.contributors,
            "dimension_ranking": self.dimension_ranking,
            "notes": self.notes,
            "recommended_dimension": self.recommended_dimension,
            "period_count": self.period_count,
            "metric_kind": self.metric_kind,
            "degraded": self.degraded,
        }


class InsightService(Protocol):
    """异动检测、贡献度分解、下钻维度推荐（纯计算，不依赖数据库）。"""

    def detect(
        self,
        result: ExecutionStepResult,
        *,
        period_count: int = 0,
        method: str = "ratio",
        threshold: float | None = None,
        min_periods: int = 8,
    ) -> dict[str, Any]: ...

    def attribute(
        self,
        result: ExecutionStepResult,
        *,
        metric: str,
        metric_kind: str = "summable",
        period_count: int = 0,
        current: str | None = None,
        previous: str | None = None,
        top_k: int = 5,
    ) -> AttributionResult: ...

    def suggest_drilldown(self, attribution: AttributionResult) -> list[str]: ...


# ---------------------------------------------------------------------------
# Trust 可信（P1 实现）
# ---------------------------------------------------------------------------


class TrustService(Protocol):
    def record_trace(self, step_result: ExecutionStepResult) -> None: ...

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
        """持久化单步轨迹：计划 JSON + 编译 SQL + 输入/输出摘要 + 耗时。"""
        ...

    def replay(self, session_id: str, step_ids: list[str]) -> list[ExecutionStepResult]: ...

    def list_trace(self, session_id: str) -> list[dict[str, Any]]: ...

    def preview_policy(self, session_id: str, plan: Mapping[str, Any]) -> bool: ...


# ---------------------------------------------------------------------------
# Presentation 呈现（P2 实现）
# ---------------------------------------------------------------------------


class PresentationService(Protocol):
    def to_chart_spec(self, step_result: ExecutionStepResult) -> dict[str, Any]: ...

    def export_xlsx(self, step_result: ExecutionStepResult, target: Path) -> Path: ...

    def export_workbook(
        self,
        sheets: list[tuple[str, ExecutionStepResult]],
        target: Path,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> Path: ...

    def export_png(self, chart: Mapping[str, Any], target: Path, *, title: str = "") -> Path: ...


# ---------------------------------------------------------------------------
# Platform 平台支撑
# ---------------------------------------------------------------------------


class AuthProvider(Protocol):
    """认证抽象；MVP 为本地账号（bcrypt + 会话 Cookie），预留 SSO/OIDC。"""

    def hash_password(self, password: str) -> str: ...

    def verify_password(self, password: str, password_hash: str) -> bool: ...

    def create_user(self, email: str, display_name: str, password: str) -> UserIdentity: ...

    def authenticate(self, email: str, password: str) -> UserIdentity | None: ...

    def start_session(self, user_id: str) -> tuple[str, int]:
        """返回 (明文 token, 有效期秒数)。"""
        ...

    def resolve_session(self, token: str) -> UserIdentity | None: ...

    def revoke_session(self, token: str) -> None: ...


class PlatformService(Protocol):
    """ACL / 审计 / 缓存。``check_access`` 是文件级授权的唯一强制点。"""

    def check_access(
        self, user: UserIdentity, *, owner_id: str, dataset_id: str, mode: AccessMode = "read"
    ) -> None:
        """无权限时抛 ``AccessDeniedError``。"""
        ...

    def audit(
        self,
        *,
        user_id: str | None,
        action: str,
        resource_type: str | None = None,
        resource_id: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> None: ...

    def cache_get(self, key: str) -> Any | None: ...

    def cache_set(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> None: ...


# ---------------------------------------------------------------------------
# LLM Provider 抽象（P1 实现）
# ---------------------------------------------------------------------------


class LLMProvider(Protocol):
    """统一聊天 / 结构化输出 / 流式接口，业务代码不直接依赖供应商 SDK。"""

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        json_schema: Mapping[str, Any] | None = None,
        budget: Mapping[str, int] | None = None,
    ) -> dict[str, Any]: ...

    def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        budget: Mapping[str, int] | None = None,
    ) -> str: ...

    def stream(self, messages: list[dict[str, str]]) -> AsyncIterable[str]: ...


# ---------------------------------------------------------------------------
# DataConnector 数据源连接器（演进预留，不实现）
# ---------------------------------------------------------------------------


class DataConnector(Protocol):
    """为接入数据库/数仓预留；文件连接器是第一个实现。"""

    def list_tables(self) -> list[str]: ...

    def schema(self, table: str) -> list[dict[str, Any]]: ...

    def query(self, sql: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...


__all__ = [
    "AccessDeniedError",
    "AccessMode",
    "AttributionResult",
    "AuthProvider",
    "ColumnProfileData",
    "ColumnRef",
    "DType",
    "DataConnector",
    "DatasetArtifact",
    "DatasetSource",
    "DatasetStatus",
    "ExecutionService",
    "ExecutionStepResult",
    "IngestionResult",
    "IngestionService",
    "InsightService",
    "LLMProvider",
    "MetricKind",
    "ParsedTableInfo",
    "PlatformService",
    "PresentationService",
    "SemanticType",
    "SemanticsService",
    "StorageService",
    "StoredFile",
    "TableArtifact",
    "TableProfileData",
    "TrustService",
    "UserIdentity",
]
