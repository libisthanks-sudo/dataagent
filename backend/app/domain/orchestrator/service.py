"""Orchestrator 编排（架构文档 2.6 / 2.7 / 2.9）。

- 会话与多轮上下文（filter 栈）；
- 意图识别 + 计划生成（LLM 优先，规则模板降级）；
- 预览确认调度、执行分发（线程池 + job 状态机）、SSE 事件推送；
- 结论合成（LLM 可用时基于聚合结果合成，否则确定性摘要）；
- 结果缓存 ``(dataset_id, dataset_version, plan_hash)``。

本模块只依赖 ``domain/interfaces.py`` 的协议与 execution 的计划契约，
不 import 其他领域模块的实现（依赖方向见架构文档 2.11）。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain.execution.plan import (
    AnalysisPlan,
    AnomalyDetectStep,
    AttributeStep,
    ComparePeriodStep,
    DrilldownStep,
    FilterCondition,
    FilterStep,
    GroupAggStep,
    plan_hash,
    plan_preview,
    plan_summary,
    plan_to_dict,
    step_summary,
)
from app.domain.execution.profile import DatasetProfile, build_dataset_profile
from app.domain.interfaces import (
    AttributionResult,
    DatasetArtifact,
    ExecutionService,
    ExecutionStepResult,
    InsightService,
    LLMProvider,
    PlatformService,
    PresentationService,
    StorageService,
    TableArtifact,
    TrustService,
    UserIdentity,
)
from app.domain.orchestrator.context import ContextBuilder, sanitize_untrusted_text
from app.domain.orchestrator.templates import TemplatePlanner
from app.errors import (
    AppError,
    ConflictError,
    NotFoundError,
    PlanGenerationError,
    PlanValidationError,
    SessionNotFoundError,
)
from app.jobs.events import SessionEventBus
from app.jobs.pool import JobManager
from app.llm.base import LLMError, LLMUnavailableError, estimate_tokens
from app.llm.health import LLMCircuitBreaker
from app.models.entities import (
    ChatMessage,
    ChatSession,
    ColumnProfile,
    Dataset,
    Job,
    PlanRecord,
    Share,
)

logger = logging.getLogger("dataagent.orchestrator")

# 结果行只对聚合/取数类步骤暴露（filter/sort 等仅报行数，避免原始数据行外泄）
_RESULT_STEP_TYPES = {
    "group_agg",
    "compare_period",
    "anomaly_detect",
    "attribute",
    "drilldown",
    "export",
}

# 可进入 LLM 上下文的结果类型：仅聚合/分析结果，绝不含 filter/export 的明细行
_LLM_RESULT_STEP_TYPES = {
    "group_agg",
    "compare_period",
    "anomaly_detect",
    "attribute",
    "drilldown",
}

# 导出时允许出现在工作簿中的结果类型（证据表/分析结论；不含 filter/export 明细）
_EXPORT_STEP_TYPES = {
    "group_agg",
    "compare_period",
    "anomaly_detect",
    "attribute",
    "drilldown",
    "export",
}

_SHARE_TOKEN_PREFIX = "sh_"


@dataclass(slots=True)
class _ExecutionContext:
    """后台执行所需的只读快照（脱离 ORM 会话后在 worker 线程使用）。"""

    plan: AnalysisPlan
    session_id: str
    question: str
    artifact: DatasetArtifact
    sqls: list[str]
    steps: list[dict[str, Any]]
    cache_key: str
    job_id: str | None
    profile: DatasetProfile


class OrchestratorServiceImpl:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        storage: StorageService,
        execution: ExecutionService,
        insight: InsightService,
        trust: TrustService,
        presentation: PresentationService,
        platform: PlatformService,
        event_bus: SessionEventBus,
        llm: LLMProvider | None = None,
        job_manager: JobManager | None = None,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.storage = storage
        self.execution = execution
        self.insight = insight
        self.trust = trust
        self.presentation = presentation
        self.platform = platform
        self.event_bus = event_bus
        self.llm = llm
        self.job_manager = job_manager or JobManager()
        self.context_builder = ContextBuilder(settings)
        self.template_planner = TemplatePlanner(settings)
        # LLM 熔断 / 重试 / 用量计量（P3 加固；进程内状态，重启后重新探测）
        self._llm_breaker = LLMCircuitBreaker(
            failure_threshold=settings.llm_circuit_failures,
            cooldown_seconds=settings.llm_circuit_cooldown_seconds,
            max_retries=settings.llm_retry_attempts,
        )
        self._llm_probe_stop = threading.Event()
        self._llm_probe_thread: threading.Thread | None = None
        # 结果缓存命中统计（P3 成本可观测性）
        self._cache_lock = threading.Lock()
        self._cache_hits = 0
        self._cache_misses = 0

    # ==================================================================
    # 会话
    # ==================================================================
    def create_session(
        self, user: UserIdentity, dataset: Dataset, title: str | None
    ) -> dict[str, Any]:
        if dataset.status != "ready":
            raise AppError(
                "数据集尚未就绪，无法开始分析", code="DATASET_NOT_READY", status_code=409
            )
        with self.session_factory() as db:  # type: Session
            chat = ChatSession(
                user_id=user.id,
                dataset_id=dataset.id,
                dataset_version=dataset.version,
                title=(title or "").strip()[:200] or f"{dataset.name} 分析",
                preview_enabled=True,
                filters=[],
            )
            db.add(chat)
            db.commit()
            db.refresh(chat)
            self.platform.audit(
                user_id=user.id,
                action="session.create",
                resource_type="session",
                resource_id=chat.id,
                summary={"dataset_id": dataset.id, "dataset_version": chat.dataset_version},
            )
            return _session_dict(chat)

    def update_session(
        self, user: UserIdentity, session_id: str, *, preview_enabled: bool | None
    ) -> dict[str, Any]:
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            if preview_enabled is not None:
                chat.preview_enabled = bool(preview_enabled)
            db.commit()
            if preview_enabled is not None:
                self.platform.audit(
                    user_id=user.id,
                    action="session.update",
                    resource_type="session",
                    resource_id=chat.id,
                    summary={"preview_enabled": bool(preview_enabled)},
                )
            return _session_dict(chat)

    def session_payload(self, user: UserIdentity, session_id: str) -> dict[str, Any]:
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            messages = db.scalars(
                select(ChatMessage)
                .where(ChatMessage.session_id == chat.id)
                .order_by(ChatMessage.created_at, ChatMessage.id)
            ).all()
            payload = _session_dict(chat)
            payload["messages"] = [
                {
                    "id": message.id,
                    "role": message.role,
                    "content": message.content,
                    "plan_id": message.plan_id,
                    "created_at": _utc_iso(message.created_at),
                }
                for message in messages
            ]
            return payload

    # ==================================================================
    # 导出 / 分享 / 回放
    # ==================================================================
    def export_session(
        self,
        user: UserIdentity,
        session_id: str,
        *,
        export_format: str,
        step_id: str | None = None,
    ) -> tuple[Path, str]:
        """导出会话分析结果：xlsx（多 Sheet 证据表）或 png（图表）。"""
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            dataset = self._load_dataset(db, chat.dataset_id)
            title = chat.title
            dataset_name = dataset.name
            version = chat.dataset_version
            chat_id = chat.id
            # 导出 S2 取数步骤时需要重新执行其 SQL 才能拿到完整明细（轨迹只存预览）
            artifact = self._dataset_artifact(dataset, version)

        trace_items = self.trust.list_trace(chat_id)
        candidates = [
            item
            for item in trace_items
            if item.get("status") == "succeeded"
            and item.get("step_type") in _EXPORT_STEP_TYPES
            and (item.get("output_summary") or {}).get("rows")
        ]
        if step_id:
            candidates = [item for item in candidates if item.get("step_id") == step_id]
        if not candidates:
            raise AppError(
                "没有可导出的分析结果，请先完成一次分析"
                if not step_id
                else "指定步骤没有可导出的结果",
                code="EXPORT_EMPTY",
                status_code=409,
            )

        export_dir = self.storage.dataset_dir(f"exports-{chat_id}")
        if export_format == "xlsx":
            sheets: list[tuple[str, ExecutionStepResult]] = []
            for item in candidates:
                sheets.append(
                    (
                        _sheet_label(str(item.get("summary") or "分析结果")),
                        self._materialize_export_result(item, artifact),
                    )
                )
            filename = _export_filename(title, "xlsx")
            path = self.presentation.export_workbook(
                sheets,
                export_dir / filename,
                metadata={
                    "会话": title,
                    "数据集": dataset_name,
                    "数据集版本": version,
                    "导出时间": _now().isoformat().replace("+00:00", "Z"),
                    "分析步骤数": len(sheets),
                },
            )
        elif export_format == "png":
            result = self._materialize_export_result(candidates[-1], artifact)
            chart = self.presentation.to_chart_spec(result)
            filename = _export_filename(title, "png")
            path = self.presentation.export_png(chart, export_dir / filename, title=title)
        else:
            raise AppError("不支持的导出格式（仅 xlsx / png）", code="BAD_REQUEST", status_code=400)

        self.platform.audit(
            user_id=user.id,
            action="session.export",
            resource_type="session",
            resource_id=chat_id,
            summary={
                "format": export_format,
                "step_id": step_id or candidates[-1].get("step_id"),
                "filename": filename,
            },
        )
        return path, filename

    def _materialize_export_result(
        self, item: dict[str, Any], artifact: DatasetArtifact
    ) -> ExecutionStepResult:
        """导出 S2 取数结果：重新执行其 SQL 拿完整明细（轨迹中只有 50 行预览）。"""
        if item.get("step_type") != "export" or not item.get("sql"):
            return _result_from_trace(item)
        results = self.execution.execute(
            [str(item["sql"])],
            artifact,
            step_ids=[str(item.get("step_id") or "export")],
            step_types=["export"],
        )
        if not results or results[0].status != "succeeded":
            error = results[0].error if results else "取数步骤没有返回结果"
            raise AppError(f"导出取数失败：{error}", code="EXPORT_FAILED", status_code=500)
        return results[0]

    def create_share(self, user: UserIdentity, session_id: str) -> dict[str, Any]:
        """生成只读分享链接（能力 token；库中只存摘要）。"""
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            dataset = self._load_dataset(db, chat.dataset_id)
            token = _SHARE_TOKEN_PREFIX + secrets.token_urlsafe(24)
            share = Share(
                session_id=chat.id,
                dataset_id=dataset.id,
                dataset_version=chat.dataset_version,
                token_hash=_hash_share_token(token),
                created_by=user.id,
            )
            db.add(share)
            db.commit()
            db.refresh(share)
            created_at = _utc_iso(share.created_at)
            chat_id = chat.id
            locked_version = chat.dataset_version

        self.platform.audit(
            user_id=user.id,
            action="session.share",
            resource_type="session",
            resource_id=chat_id,
            summary={"dataset_id": dataset.id, "dataset_version": locked_version},
        )
        return {
            "token": token,
            "url": f"/share/{token}",
            "created_at": created_at,
            "dataset_version": locked_version,
        }

    def share_payload(self, token: str) -> dict[str, Any]:
        """公开只读回放视图：轨迹 + 已存结果 + 对锁定快照的确定性重执行。"""
        with self.session_factory() as db:  # type: Session
            share = db.scalar(select(Share).where(Share.token_hash == _hash_share_token(token)))
            if share is None:
                raise NotFoundError("分享链接不存在或已失效")
            chat = db.get(ChatSession, share.session_id)
            dataset = db.get(Dataset, share.dataset_id)
            if chat is None or dataset is None:
                raise NotFoundError("分享的数据集已被删除")
            messages = db.scalars(
                select(ChatMessage)
                .where(ChatMessage.session_id == chat.id)
                .order_by(ChatMessage.created_at, ChatMessage.id)
            ).all()
            plans = db.scalars(
                select(PlanRecord)
                .where(PlanRecord.session_id == chat.id)
                .order_by(PlanRecord.created_at, PlanRecord.id)
            ).all()
            payload: dict[str, Any] = {
                "token": token,
                "created_at": _utc_iso(share.created_at),
                "dataset": {
                    "id": dataset.id,
                    "name": dataset.name,
                    "version": share.dataset_version,
                    "row_count": dataset.row_count,
                    "table_count": dataset.table_count,
                },
                "session": {
                    "id": chat.id,
                    "title": chat.title,
                    "created_at": _utc_iso(chat.created_at),
                    "dataset_version": share.dataset_version,
                },
                "messages": [
                    {
                        "id": message.id,
                        "role": message.role,
                        "content": message.content,
                        "created_at": _utc_iso(message.created_at),
                    }
                    for message in messages
                ],
                "plans": [
                    {
                        "id": plan.id,
                        "intent": plan.intent,
                        "status": plan.status,
                        "created_at": _utc_iso(plan.created_at),
                        **plan_preview_from_data(plan.plan or {}),
                    }
                    for plan in plans
                ],
            }
            # 必须在会话内构建工件：Dataset.tables 是懒加载关系
            artifact = self._dataset_artifact(dataset, share.dataset_version)
            session_id = chat.id

        # 分享视图不得出现 S2 取数明细：轨迹里的 export 结果行在这里统一剥离。
        trace_items = [_share_safe_trace_item(item) for item in self.trust.list_trace(session_id)]
        charts: list[dict[str, Any]] = []
        for item in trace_items:
            if item.get("step_type") not in _RESULT_STEP_TYPES:
                continue
            if not (item.get("output_summary") or {}).get("rows"):
                continue
            result = _result_from_trace(item)
            charts.append(
                {"step_id": result.step_id, "chart": self.presentation.to_chart_spec(result)}
            )
        payload["trace"] = trace_items
        payload["charts"] = charts
        payload["replay"] = self._replay_latest_plan(session_id, artifact)
        return payload

    def _replay_latest_plan(self, session_id: str, artifact: DatasetArtifact) -> dict[str, Any]:
        with self.session_factory() as db:  # type: Session
            plan_record = db.scalar(
                select(PlanRecord)
                .where(PlanRecord.session_id == session_id, PlanRecord.status == "succeeded")
                .order_by(PlanRecord.created_at.desc(), PlanRecord.id.desc())
                .limit(1)
            )
            plan_data = dict(plan_record.plan or {}) if plan_record is not None else None
            plan_id = plan_record.id if plan_record is not None else None
            sqls = list(plan_record.compiled_sql or []) if plan_record is not None else []
            if plan_record is None:
                return {"available": False, "verified": False, "results": [], "charts": []}
        try:
            plan = parse_plan_for_user(plan_data)
            results = self.execution.execute(
                sqls,
                artifact,
                step_ids=[step.id for step in plan.steps],
                step_types=[step.type for step in plan.steps],
            )
        except Exception as exc:  # pragma: no cover - 分享页对执行失败给出明确说明
            logger.warning("分享回放失败 session=%s：%s", session_id, _brief(exc))
            return {
                "available": True,
                "verified": False,
                "plan_id": plan_id,
                "error": _brief(exc),
                "results": [],
                "charts": [],
            }
        result_payloads: list[dict[str, Any]] = []
        charts: list[dict[str, Any]] = []
        for result in results:
            # export 是 S2 取数（最多 5 万行明细），回放视图只给轨迹不给原始数据行，
            # 否则任何拿到分享链接的人都能下载整表明细。
            visible_rows = (
                result.rows
                if result.step_type in _RESULT_STEP_TYPES and result.step_type != "export"
                else []
            )
            result_payloads.append(
                {
                    "step_id": result.step_id,
                    "step_type": result.step_type,
                    "columns": result.columns,
                    "rows": visible_rows,
                    "row_count": result.row_count,
                    "truncated": result.truncated,
                    "status": result.status,
                    "duration_ms": result.duration_ms,
                }
            )
            if visible_rows:
                charts.append(
                    {
                        "step_id": result.step_id,
                        "chart": self.presentation.to_chart_spec(result),
                    }
                )
        return {
            "available": True,
            "verified": bool(results) and all(item.status == "succeeded" for item in results),
            "plan_id": plan_id,
            "results": result_payloads,
            "charts": charts,
        }

    # ==================================================================
    # 用户消息 → 计划（预览确认 / 直接执行）
    # ==================================================================
    def on_user_message(self, user: UserIdentity, session_id: str, text: str) -> dict[str, Any]:
        content = str(text or "").strip()
        if not content:
            raise AppError("消息内容不能为空", code="BAD_REQUEST", status_code=400)
        if len(content) > 2000:
            raise AppError("问题过长（上限 2000 字）", code="BAD_REQUEST", status_code=400)

        # 1) 只读取上下文（短事务）：LLM 计划生成期间绝不持有数据库写事务
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            dataset = self._load_dataset(db, chat.dataset_id)
            profile_dict = self._profile_context(db, dataset, chat.dataset_version)
            profile = build_dataset_profile(profile_dict)
            history = self._recent_history(db, chat.id)
            filters = list(chat.filters or [])
            metric_context = chat.metric_context
            chat_id = chat.id
            dataset_id = dataset.id
            dataset_version = chat.dataset_version

        plan, degraded, notes = self._generate_plan(
            content, profile, profile_dict, history, filters, metric_context
        )
        plan_data = plan_to_dict(plan)
        compiled = self.execution.compile(plan_data, profile_dict)
        preview = self.trust.preview_policy(chat_id, plan_data)
        status = "pending_confirmation" if preview else "confirmed"

        # 2) 持久化消息 / 计划 / job（短事务）
        with self.session_factory() as db:  # type: Session
            chat = db.get(ChatSession, chat_id)
            assert chat is not None
            user_message = ChatMessage(session_id=chat_id, role="user", content=content)
            db.add(user_message)
            db.flush()
            plan_record = PlanRecord(
                session_id=chat_id,
                message_id=user_message.id,
                intent=plan.intent,
                status=status,
                plan=plan_data,
                compiled_sql=compiled,
            )
            db.add(plan_record)
            db.flush()

            preview_payload = None
            job_id: str | None = None
            if preview:
                db.add(
                    ChatMessage(
                        session_id=chat_id,
                        role="assistant",
                        content="已生成分析计划，请确认后执行。",
                        plan_id=plan_record.id,
                    )
                )
                preview_payload = {
                    "id": plan_record.id,
                    "status": "pending_confirmation",
                    "degraded": degraded,
                    "notes": notes,
                    **plan_preview(plan, compiled),
                }
            else:
                job = self._create_job(db, chat, plan_record)
                job_id = job.id
            db.commit()
            message_id = user_message.id
            plan_id = plan_record.id

        # 审计只记操作元信息：不记录用户问题原文与任何数据行
        self.platform.audit(
            user_id=user.id,
            action="session.message",
            resource_type="session",
            resource_id=chat_id,
            summary={
                "dataset_id": dataset_id,
                "dataset_version": dataset_version,
                "plan_id": plan_id,
                "intent": plan.intent,
                "step_count": len(plan.steps),
                "preview_required": preview,
                "degraded": degraded,
            },
        )

        self.event_bus.publish(
            chat_id,
            "plan_ready",
            {
                "id": plan_id,
                "status": status,
                "message_id": message_id,
                "degraded": degraded,
                "notes": notes,
                **plan_preview(plan, compiled),
            },
        )
        # 本次执行事件的起点：客户端从这个序号之后接入 SSE，避免重放上一轮事件
        # （上一轮的 done 会让新连接立即关闭，多轮对话因此失效）。
        stream_from = self.event_bus.current_seq(chat.id)
        if not preview:
            self._submit(plan_id, job_id)
        return {
            "message_id": message_id,
            "plan": preview_payload,
            "job_id": job_id,
            "degraded": degraded,
            "notes": notes,
            "stream_from": stream_from,
        }

    def confirm_plan(
        self,
        user: UserIdentity,
        session_id: str,
        plan_id: str,
        *,
        approved: bool,
        steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            plan_record = db.get(PlanRecord, plan_id)
            if plan_record is None or plan_record.session_id != chat.id:
                raise SessionNotFoundError("分析计划不存在或无权访问")
            if plan_record.status != "pending_confirmation":
                raise ConflictError("该计划已处理，请重新发送问题")
            if not approved:
                plan_record.status = "cancelled"
                db.add(
                    ChatMessage(
                        session_id=chat.id,
                        role="assistant",
                        content="已取消本次分析计划，未执行任何步骤。",
                        plan_id=plan_record.id,
                    )
                )
                db.commit()
                self.event_bus.publish(
                    chat.id, "done", {"plan_id": plan_record.id, "status": "cancelled"}
                )
                self.platform.audit(
                    user_id=user.id,
                    action="plan.cancel",
                    resource_type="plan",
                    resource_id=plan_record.id,
                    summary={"session_id": chat.id},
                )
                return {
                    "status": "cancelled",
                    "plan_id": plan_record.id,
                    "stream_from": self.event_bus.current_seq(chat.id),
                }

            dataset = self._load_dataset(db, chat.dataset_id)
            profile_dict = self._profile_context(db, dataset, chat.dataset_version)
            if steps is not None:
                plan_data = dict(plan_record.plan or {})
                plan_data["steps"] = steps
                plan = parse_plan_for_user(plan_data)
                self.execution.validate(plan_to_dict(plan), profile_dict)
                plan_record.plan = plan_to_dict(plan)
                plan_record.compiled_sql = self.execution.compile(plan_to_dict(plan), profile_dict)
            else:
                self.execution.validate(plan_record.plan, profile_dict)

            plan_record.status = "confirmed"
            job = self._create_job(db, chat, plan_record)
            job_id = job.id
            step_count = len(plan_record.plan.get("steps") or [])
            db.commit()

        self.platform.audit(
            user_id=user.id,
            action="plan.confirm",
            resource_type="plan",
            resource_id=plan_record.id,
            summary={
                "session_id": session_id,
                "edited": steps is not None,
                "step_count": step_count,
            },
        )
        # 执行事件的起点：客户端从这里之后接入 SSE（跳过历史 done，支持多轮对话）。
        stream_from = self.event_bus.current_seq(session_id)
        self._submit(plan_record.id, job_id)
        return {
            "status": "executing",
            "plan_id": plan_record.id,
            "job_id": job_id,
            "stream_from": stream_from,
        }

    # ==================================================================
    # 后台执行
    # ==================================================================
    def run_plan(self, plan_id: str, job_id: str | None = None) -> None:
        context = self._prepare_execution(plan_id, job_id)
        if context is None:
            return
        plan = context.plan
        session_id = context.session_id
        question = context.question

        cached = self.platform.cache_get(context.cache_key)
        with self._cache_lock:
            if cached is not None:
                self._cache_hits += 1
            else:
                self._cache_misses += 1
        try:
            if cached:
                results = [ExecutionStepResult(**item) for item in cached]
                self._replay_cached(session_id, plan_id, context.steps, results, question)
            else:
                results = self.execution.execute(
                    context.sqls,
                    context.artifact,
                    step_ids=[step["id"] for step in context.steps],
                    step_types=[str(step.get("type") or "") for step in context.steps],
                    on_step_start=lambda index, step_id: self._on_step_start(
                        session_id, context.steps, index, step_id
                    ),
                    on_step_done=lambda result: self._on_step_done(
                        session_id, plan_id, plan, context.steps, result, question
                    ),
                )
                if results and all(result.status == "succeeded" for result in results):
                    self.platform.cache_set(
                        context.cache_key,
                        [dataclasses.asdict(result) for result in results],
                        ttl_seconds=self.settings.cache_ttl_seconds,
                    )
        except Exception as exc:  # pragma: no cover - 编排级兜底
            logger.exception("计划执行异常 plan_id=%s", plan_id)
            self._finish_failure(plan_id, job_id, session_id, question, plan, str(exc), results=[])
            return

        insights = self._build_insights(context.plan, results, context.profile)
        failed = [result for result in results if result.status in {"failed", "timeout"}]
        if failed:
            self._finish_partial(
                plan_id, job_id, session_id, question, plan, results, failed, insights
            )
            return
        self._finish_success(plan_id, job_id, session_id, question, plan, results, insights)

    # ------------------------------------------------------------------
    def _prepare_execution(self, plan_id: str, job_id: str | None) -> _ExecutionContext | None:
        with self.session_factory() as db:  # type: Session
            plan_record = db.get(PlanRecord, plan_id)
            if plan_record is None:
                self._update_job(db, job_id, "failed", "计划不存在")
                db.commit()
                return None
            chat = db.get(ChatSession, plan_record.session_id)
            dataset = db.get(Dataset, chat.dataset_id) if chat else None
            if chat is None or dataset is None:
                plan_record.status = "failed"
                self._update_job(db, job_id, "failed", "会话或数据集不存在")
                db.commit()
                return None
            try:
                plan = parse_plan_for_user(plan_record.plan)
            except PlanValidationError as exc:
                plan_record.status = "failed"
                self._update_job(db, job_id, "failed", exc.message)
                self._reject_in_background(db, chat.id, plan_id, exc.message)
                db.commit()
                return None

            plan_record.status = "running"
            self._update_job(db, job_id, "running")
            try:
                profile_dict = self._profile_context(db, dataset, chat.dataset_version)
                profile = build_dataset_profile(profile_dict)
                artifact = self._dataset_artifact(dataset, chat.dataset_version)
                sqls = list(plan_record.compiled_sql or [])
                if not sqls:
                    sqls = self.execution.compile(plan_to_dict(plan), profile_dict)
            except Exception as exc:
                logger.exception("执行准备失败 plan_id=%s", plan_id)
                plan_record.status = "failed"
                self._update_job(db, job_id, "failed", str(exc))
                self._reject_in_background(db, chat.id, plan_id, str(exc))
                db.commit()
                return None
            step_payloads = _step_payloads(plan)
            question = self._last_user_question(db, chat.id)
            cache_key = _execution_cache_key(
                dataset.id, chat.dataset_version, plan_hash(_executable(plan))
            )
            db.commit()
            return _ExecutionContext(
                plan=plan,
                session_id=chat.id,
                question=question,
                artifact=artifact,
                sqls=sqls,
                steps=step_payloads,
                cache_key=cache_key,
                job_id=job_id,
                profile=profile,
            )

    def _replay_cached(
        self,
        session_id: str,
        plan_id: str,
        step_payloads: list[dict[str, Any]],
        results: list[ExecutionStepResult],
        question: str,
    ) -> None:
        """缓存命中：不重算，但仍按步骤推送事件并写入轨迹（标记 cached）。"""
        for index, result in enumerate(results):
            self._on_step_start(session_id, step_payloads, index, result.step_id)
            self._publish_step_result(session_id, result, question)
            self._record_trace(session_id, plan_id, result, step_payloads, index, cached=True)
            self.event_bus.publish(
                session_id,
                "trace_update",
                {
                    "step_id": result.step_id,
                    "status": result.status,
                    "duration_ms": result.duration_ms,
                    "row_count": result.row_count,
                    "cached": True,
                },
            )

    def _on_step_start(
        self,
        session_id: str,
        step_payloads: list[dict[str, Any]],
        index: int,
        step_id: str,
    ) -> None:
        step = step_payloads[index] if index < len(step_payloads) else {}
        self.event_bus.publish(
            session_id,
            "step_started",
            {
                "step_id": step_id,
                "step_type": step.get("type"),
                "summary": step.get("summary") or "",
            },
        )

    def _on_step_done(
        self,
        session_id: str,
        plan_id: str,
        plan: AnalysisPlan,
        step_payloads: list[dict[str, Any]],
        result: ExecutionStepResult,
        question: str,
    ) -> None:
        index = next(
            (i for i, step in enumerate(step_payloads) if step.get("id") == result.step_id), 0
        )
        self._publish_step_result(session_id, result, question)
        self._record_trace(session_id, plan_id, result, step_payloads, index, cached=False)
        self.event_bus.publish(
            session_id,
            "trace_update",
            {
                "step_id": result.step_id,
                "status": result.status,
                "duration_ms": result.duration_ms,
                "row_count": result.row_count,
            },
        )

    def _publish_step_result(
        self, session_id: str, result: ExecutionStepResult, question: str
    ) -> None:
        self.event_bus.publish(
            session_id,
            "step_done",
            {
                "step_id": result.step_id,
                "status": result.status,
                "duration_ms": result.duration_ms,
                "row_count": result.row_count,
                "truncated": result.truncated,
                "error": result.error,
            },
        )
        # 只有聚合类步骤向前端/轨迹暴露结果行；filter/sort 等细节步骤只报行数，
        # 避免把原始数据行推给客户端与轨迹（架构文档 2.6 的同一原则）。
        if result.rows and result.step_type in _RESULT_STEP_TYPES:
            display = _with_share(question, result)
            if result.step_type == "export":
                # S2 取数可到 export_max_rows；SSE 只推前 50 行预览，完整文件走导出接口
                display = dataclasses.replace(
                    display,
                    rows=display.rows[: self.settings.result_max_rows],
                    columns=display.columns[: self.settings.result_max_columns],
                    truncated=True,
                )
            self.event_bus.publish(
                session_id,
                "result",
                {
                    "step_id": display.step_id,
                    "step_type": display.step_type,
                    "columns": display.columns,
                    "rows": [
                        [row.get(column) for column in display.columns] for row in display.rows
                    ],
                    "total_rows": display.total_rows or display.row_count,
                    "truncated": display.truncated,
                },
            )

    def _record_trace(
        self,
        session_id: str,
        plan_id: str,
        result: ExecutionStepResult,
        step_payloads: list[dict[str, Any]],
        index: int,
        *,
        cached: bool,
    ) -> None:
        step = step_payloads[index] if index < len(step_payloads) else {}
        try:
            with self.session_factory() as db:  # type: Session
                version = 1
                chat = db.get(ChatSession, session_id)
                if chat is not None:
                    version = chat.dataset_version
            if result.step_type in _RESULT_STEP_TYPES:
                # S2 取数可能到 export_max_rows：轨迹只存预览摘要，避免 DB JSON 膨胀
                trace_result = (
                    dataclasses.replace(
                        result,
                        rows=result.rows[: self.settings.result_max_rows],
                        truncated=True,
                    )
                    if result.step_type == "export"
                    else result
                )
            else:
                trace_result = dataclasses.replace(result, rows=[])
            self.trust.record_step(
                session_id=session_id,
                plan_id=plan_id,
                dataset_version=version,
                sequence=index,
                step=step,
                result=trace_result,
                cached=cached,
            )
        except Exception:  # pragma: no cover - 轨迹失败不阻断主链路
            logger.exception("轨迹写入失败 step=%s", result.step_id)

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------
    def _finish_success(
        self,
        plan_id: str,
        job_id: str | None,
        session_id: str,
        question: str,
        plan: AnalysisPlan,
        results: list[ExecutionStepResult],
        insights: dict[str, Any] | None = None,
    ) -> None:
        insight_payload = insights or {}
        final = next((result for result in reversed(results) if result.status == "succeeded"), None)
        chart = self.presentation.to_chart_spec(final) if final is not None and final.rows else None
        if chart is not None and final is not None:
            self.event_bus.publish(
                session_id,
                "charts",
                {"step_id": final.step_id, "chart": chart, "insights": insight_payload},
            )

        notes: list[str] = []
        answer = self._compose_answer(question, plan, results, notes)
        answer = _append_plan_degradation(answer, plan)
        answer = _append_insight_summary(answer, insight_payload)

        with self.session_factory() as db:  # type: Session
            plan_record = db.get(PlanRecord, plan_id)
            chat = db.get(ChatSession, session_id)
            if plan_record is not None:
                plan_record.status = "succeeded"
                plan_record.updated_at = _now()
            if chat is not None:
                _merge_filters(chat, plan)
                _merge_metric_context(chat, plan)
                db.add(
                    ChatMessage(
                        session_id=session_id,
                        role="assistant",
                        content=answer,
                        plan_id=plan_id,
                    )
                )
            self._update_job(db, job_id, "succeeded")
            db.commit()

        self._emit_answer(session_id, answer)
        self.event_bus.publish(
            session_id,
            "done",
            {
                "plan_id": plan_id,
                "job_id": job_id,
                "status": "succeeded",
                "notes": notes,
                "insights": insight_payload,
                "suggestions": list(insight_payload.get("suggestions") or []),
            },
        )

    def _finish_partial(
        self,
        plan_id: str,
        job_id: str | None,
        session_id: str,
        question: str,
        plan: AnalysisPlan,
        results: list[ExecutionStepResult],
        failed: list[ExecutionStepResult],
        insights: dict[str, Any] | None = None,
    ) -> None:
        timed_out = any(result.status == "timeout" for result in failed)
        notes = [result.error for result in failed if result.error]
        degraded_note = (
            "部分步骤超时，已返回已完成步骤的部分结论（降级）"
            if timed_out
            else "部分步骤失败，已返回已完成步骤的部分结论（降级）"
        )
        notes.append(degraded_note)
        succeeded = [result for result in results if result.status == "succeeded"]
        insight_payload = insights or {}
        if succeeded:
            answer = self._compose_answer(question, plan, succeeded, notes)
            answer = _append_plan_degradation(answer, plan)
            answer = _append_insight_summary(answer, insight_payload)
            answer += f"\n\n> {degraded_note}"
        else:
            answer = "分析未能完成：" + "；".join(notes)

        with self.session_factory() as db:  # type: Session
            plan_record = db.get(PlanRecord, plan_id)
            if plan_record is not None:
                plan_record.status = "timeout" if timed_out else "failed"
                plan_record.updated_at = _now()
            db.add(
                ChatMessage(
                    session_id=session_id, role="assistant", content=answer, plan_id=plan_id
                )
            )
            self._update_job(db, job_id, "timeout" if timed_out else "failed", "；".join(notes))
            db.commit()

        self.event_bus.publish(
            session_id,
            "error",
            {
                "plan_id": plan_id,
                "status": "timeout" if timed_out else "failed",
                "message": degraded_note,
                "notes": notes,
            },
        )
        self._emit_answer(session_id, answer)
        self.event_bus.publish(
            session_id,
            "done",
            {
                "plan_id": plan_id,
                "job_id": job_id,
                "status": "partial" if succeeded else ("timeout" if timed_out else "failed"),
                "notes": notes,
                "insights": insight_payload,
                "suggestions": list(insight_payload.get("suggestions") or []),
            },
        )

    def _finish_failure(
        self,
        plan_id: str,
        job_id: str | None,
        session_id: str,
        question: str,
        plan: AnalysisPlan | None,
        error: str,
        *,
        results: list[ExecutionStepResult],
    ) -> None:
        message = f"分析执行失败：{error}"
        with self.session_factory() as db:  # type: Session
            plan_record = db.get(PlanRecord, plan_id)
            if plan_record is not None:
                plan_record.status = "failed"
                plan_record.updated_at = _now()
            db.add(
                ChatMessage(
                    session_id=session_id, role="assistant", content=message, plan_id=plan_id
                )
            )
            self._update_job(db, job_id, "failed", error)
            db.commit()
        self.event_bus.publish(
            session_id, "error", {"plan_id": plan_id, "status": "failed", "message": message}
        )
        self._emit_answer(session_id, message)
        self.event_bus.publish(
            session_id,
            "done",
            {"plan_id": plan_id, "job_id": job_id, "status": "failed", "notes": [error]},
        )

    # ==================================================================
    # 计划生成
    # ==================================================================
    def _generate_plan(
        self,
        question: str,
        profile: DatasetProfile,
        profile_dict: dict[str, Any],
        history: list[dict[str, str]],
        filters: list[dict[str, Any]],
        metric_context: str | None = None,
    ) -> tuple[AnalysisPlan, bool, list[str]]:
        notes: list[str] = []
        llm_configured = self.llm is not None
        if llm_configured and self._llm_available():
            try:
                plan = self._llm_plan(
                    question, profile, profile_dict, history, filters, metric_context
                )
                return plan, False, notes
            except (LLMError, PlanValidationError, PlanGenerationError) as exc:
                logger.warning("LLM 计划生成失败，降级模板：%s", _brief(exc))
                if isinstance(exc, LLMUnavailableError):
                    notes.append("LLM 熔断中，已进入引导式降级；恢复后会自动切回对话模式。")
                else:
                    notes.append("LLM 计划生成不可用，已切换到规则模板：" + _brief(exc))
                return self._template_plan(
                    question,
                    profile,
                    profile_dict,
                    filters,
                    notes,
                    degraded=True,
                    metric_context=metric_context,
                )
        if llm_configured:
            notes.append("LLM 连续失败，已进入引导式降级；恢复后会自动切回对话模式。")
            return self._template_plan(
                question,
                profile,
                profile_dict,
                filters,
                notes,
                degraded=True,
                metric_context=metric_context,
            )
        return self._template_plan(
            question,
            profile,
            profile_dict,
            filters,
            notes,
            degraded=False,
            metric_context=metric_context,
        )

    def _template_plan(
        self,
        question: str,
        profile: DatasetProfile,
        profile_dict: dict[str, Any],
        filters: list[dict[str, Any]],
        notes: list[str],
        *,
        degraded: bool,
        metric_context: str | None = None,
    ) -> tuple[AnalysisPlan, bool, list[str]]:
        try:
            template = self.template_planner.build(question, profile, filters, metric_context)
            self.execution.validate(plan_to_dict(template.plan), profile_dict)
        except PlanValidationError as template_exc:
            raise PlanGenerationError(
                f"计划生成与模板降级均失败：{_brief(template_exc)}"
            ) from template_exc
        notes.extend(template.notes)
        if template.degraded_reason:
            degraded = True
            if template.degraded_reason not in notes:
                notes.append(template.degraded_reason)
        return template.plan, degraded, notes

    def _llm_plan(
        self,
        question: str,
        profile: DatasetProfile,
        profile_dict: dict[str, Any],
        history: list[dict[str, str]],
        filters: list[dict[str, Any]],
        metric_context: str | None = None,
    ) -> AnalysisPlan:
        assert self.llm is not None
        messages = self.context_builder.plan_messages(
            dataset=profile,
            question=question,
            filters=filters,
            history=history,
            metric_context=metric_context,
        )
        repair_note: str | None = None
        attempts = 0
        while True:
            budget = {
                "input_tokens": self.settings.llm_input_token_budget,
                "output_tokens": self.settings.llm_output_token_budget,
            }
            if repair_note:
                messages = self.context_builder.plan_messages(
                    dataset=profile,
                    question=question,
                    filters=filters,
                    history=history,
                    repair_note=repair_note,
                    metric_context=metric_context,
                )
            response = self._invoke_llm(
                lambda payload, _budget=budget: self.llm.complete(  # type: ignore[union-attr]
                    payload,
                    json_schema=AnalysisPlan.model_json_schema(),
                    budget=_budget,
                ),
                messages,
                budget=budget,
            )
            try:
                plan = parse_plan_for_user(response)
                self.execution.validate(plan_to_dict(plan), profile_dict)
                self._ensure_absolute_period(question, plan, profile)
                return plan
            except PlanValidationError as exc:
                if attempts >= self.settings.llm_plan_repair_attempts:
                    raise
                attempts += 1
                repair_note = _validation_feedback(exc)

    def _ensure_absolute_period(
        self, question: str, plan: AnalysisPlan, profile: DatasetProfile
    ) -> None:
        """B2 兜底：问题点名绝对年月时，LLM 计划必须包含对应时间筛选。

        缺失时抛 ``PlanGenerationError``，由 ``_generate_plan`` 回退到确定性
        模板（会生成筛选或给出可纠正的周期提示），杜绝静默聚合全量。
        """
        expected = self.template_planner.absolute_period_filter_for(question, profile)
        if expected is None or _plan_covers_condition(plan, expected):
            return
        raise PlanGenerationError(
            "LLM 计划未包含问题点名的绝对周期筛选（为保证口径，已改用规则模板）"
        )

    # ==================================================================
    # 引导式模板与 LLM 健康状态
    # ==================================================================
    def llm_status(self) -> dict[str, Any]:
        """当前 LLM 可用性 / 熔断状态 / 用量与结果缓存统计（前端据此切换模式）。"""
        snapshot = self._llm_breaker.snapshot()
        available = self.llm is not None and bool(snapshot["available"])
        with self._cache_lock:
            cache_stats = {"hits": self._cache_hits, "misses": self._cache_misses}
        return {
            "llm_configured": self.llm is not None,
            "llm_available": available,
            "mode": "assistant" if available else "guided",
            "retry_after_seconds": int(snapshot["retry_after_seconds"]),
            "last_error": snapshot["last_error"] if not available else None,
            "llm_state": str(snapshot["state"]),
            "usage": dict(snapshot["usage"]),
            "result_cache": cache_stats,
        }

    def _llm_available(self) -> bool:
        return self.llm is not None and self._llm_breaker.is_available()

    # ------------------------------------------------------------------
    # LLM 调用：输入预算兜底 + 瞬时故障重试 1 次 + 熔断/用量计量
    # ------------------------------------------------------------------
    def _invoke_llm(
        self,
        call: Any,
        messages: list[dict[str, str]],
        *,
        budget: dict[str, int],
    ) -> Any:
        """执行一次 LLM 调用（含一次重试）；熔断打开时快速失败走模板降级。"""
        fitted = self.context_builder.fit_input_budget(
            messages, int(budget.get("input_tokens", self.settings.llm_input_token_budget))
        )
        if not self._llm_breaker.acquire():
            raise LLMUnavailableError()
        input_tokens = self.context_builder.estimated_tokens(fitted)
        attempts = 0
        while True:
            self._llm_breaker.record_attempt()
            try:
                value = call(fitted)
            except LLMError as exc:
                self._llm_breaker.record_failure(exc)
                if exc.retryable and self._llm_breaker.allow_retry(attempts):
                    attempts += 1
                    logger.info("LLM 调用瞬时失败，重试一次：%s", _brief(exc))
                    continue
                raise
            except Exception:
                # 非 LLM 异常（编程错误等）：归还探测名额，避免熔断器卡在半开
                self._llm_breaker.abort_probe()
                raise
            self._llm_breaker.record_success()
            output_text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            self._llm_breaker.record_usage(
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(output_text),
            )
            return value

    # ------------------------------------------------------------------
    # 熔断定时探测：冷却期结束后主动探测一次，成功后自动切回对话模式
    # ------------------------------------------------------------------
    def probe_llm(self) -> bool:
        """探测 LLM 是否恢复；返回是否恢复成功（无 LLM / 无需探测时为 False）。"""
        if self.llm is None or not self._llm_breaker.needs_probe():
            return False
        probe_budget = {"input_tokens": 32, "output_tokens": 8}
        try:
            self._invoke_llm(
                lambda payload: self.llm.complete_text(payload, budget=probe_budget),  # type: ignore[union-attr]
                [{"role": "user", "content": "ping"}],
                budget=probe_budget,
            )
        except LLMError as exc:
            logger.info("LLM 熔断探测失败，继续保持引导式降级：%s", _brief(exc))
            return False
        logger.info("LLM 熔断探测成功，已恢复对话模式")
        return True

    def start_llm_probe_loop(self) -> None:
        """启动后台定时探测线程（仅在配置了 LLM 时由应用启动钩子调用）。"""
        if self.llm is None or (self._llm_probe_thread and self._llm_probe_thread.is_alive()):
            return
        interval = max(1.0, float(self.settings.llm_probe_interval_seconds))
        self._llm_probe_stop.clear()

        def _loop() -> None:
            while not self._llm_probe_stop.wait(interval):
                try:
                    self.probe_llm()
                except Exception:  # pragma: no cover - 探测线程自愈
                    logger.exception("LLM 熔断探测线程异常")

        self._llm_probe_thread = threading.Thread(
            target=_loop, name="llm-circuit-probe", daemon=True
        )
        self._llm_probe_thread.start()

    def stop_llm_probe_loop(self) -> None:
        self._llm_probe_stop.set()
        thread = self._llm_probe_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._llm_probe_thread = None

    def capabilities(self, user: UserIdentity, session_id: str) -> dict[str, Any]:
        with self.session_factory() as db:  # type: Session
            self._load_session(db, user.id, session_id)
        return self.llm_status()

    def list_templates(self, user: UserIdentity, session_id: str) -> dict[str, Any]:
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            dataset = self._load_dataset(db, chat.dataset_id)
            profile = build_dataset_profile(
                self._profile_context(db, dataset, chat.dataset_version)
            )
        templates = self.template_planner.guided_templates(profile)
        status = self.llm_status()
        return {
            **status,
            "templates": [template.to_dict() for template in templates],
        }

    def run_template(self, user: UserIdentity, session_id: str, template_id: str) -> dict[str, Any]:
        """显式执行引导式模板：完全绕过 LLM，结果确定可复现。"""
        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            dataset = self._load_dataset(db, chat.dataset_id)
            profile_dict = self._profile_context(db, dataset, chat.dataset_version)
            profile = build_dataset_profile(profile_dict)
            template = next(
                (
                    item
                    for item in self.template_planner.guided_templates(profile)
                    if item.id == template_id
                ),
                None,
            )
            if template is None:
                raise PlanGenerationError(f"未知的引导式模板：{template_id}")

            template_result = self.template_planner.build_guided(
                template_id, profile, list(chat.filters or [])
            )
            plan_data = plan_to_dict(template_result.plan)
            compiled = self.execution.compile(plan_data, profile_dict)
            user_message = ChatMessage(session_id=chat.id, role="user", content=template.question)
            db.add(user_message)
            db.flush()
            plan_record = PlanRecord(
                session_id=chat.id,
                message_id=user_message.id,
                intent=template_result.plan.intent,
                status="pending_confirmation",
                plan=plan_data,
                compiled_sql=compiled,
            )
            db.add(plan_record)
            db.flush()
            preview = self.trust.preview_policy(chat.id, plan_data)
            plan_record.status = "pending_confirmation" if preview else "confirmed"
            notes = list(template_result.notes)
            job_id: str | None = None
            preview_payload = None
            if preview:
                db.add(
                    ChatMessage(
                        session_id=chat.id,
                        role="assistant",
                        content="已生成分析计划，请确认后执行。",
                        plan_id=plan_record.id,
                    )
                )
                preview_payload = {
                    "id": plan_record.id,
                    "status": "pending_confirmation",
                    "degraded": True,
                    "notes": notes,
                    **plan_preview(template_result.plan, compiled),
                }
            else:
                job = self._create_job(db, chat, plan_record)
                job_id = job.id
            db.commit()
            message_id = user_message.id
            plan_id = plan_record.id
            chat_id = chat.id

        self.platform.audit(
            user_id=user.id,
            action="session.template_run",
            resource_type="session",
            resource_id=chat_id,
            summary={
                "template_id": template_id,
                "plan_id": plan_id,
                "step_count": len(plan_data.get("steps") or []),
                "preview_required": preview,
            },
        )
        self.event_bus.publish(
            chat_id,
            "plan_ready",
            {
                "id": plan_id,
                "status": "pending_confirmation" if preview else "confirmed",
                "message_id": message_id,
                "degraded": True,
                "template_id": template_id,
                "notes": notes,
                **plan_preview(template_result.plan, compiled),
            },
        )
        if not preview:
            self._submit(plan_id, job_id)
        return {
            "message_id": message_id,
            "plan": preview_payload,
            "job_id": job_id,
            "degraded": True,
            "notes": notes,
            "template_id": template_id,
        }

    # ==================================================================
    # 结论合成
    # ==================================================================
    def _compose_answer(
        self,
        question: str,
        plan: AnalysisPlan,
        results: list[ExecutionStepResult],
        notes: list[str],
    ) -> str:
        # 铁律：filter/export 的明细结果不进 LLM 上下文，只允许聚合/分析结果
        usable = [
            result
            for result in results
            if result.status == "succeeded"
            and result.rows
            and result.step_type in _LLM_RESULT_STEP_TYPES
        ]
        if self.llm is not None and usable and self._llm_available():
            try:
                messages = self.context_builder.answer_messages(
                    question=question,
                    plan_summary=plan_summary(plan),
                    results=[_result_payload(result) for result in usable],
                    notes=notes,
                )
                budget = {
                    "input_tokens": self.settings.llm_input_token_budget,
                    "output_tokens": self.settings.llm_output_token_budget,
                }
                text = self._invoke_llm(
                    lambda payload, _budget=budget: self.llm.complete_text(  # type: ignore[union-attr]
                        payload, budget=_budget
                    ),
                    messages,
                    budget=budget,
                )
                if text and text.strip():
                    return text.strip()
            except LLMError as exc:
                logger.warning("LLM 结论合成失败，使用规则摘要：%s", _brief(exc))
                notes.append("LLM 回答合成失败，已使用规则摘要")
        if not usable:
            # S2 取数计划只有 export 步骤：结果行被排除在对话上下文之外，
            # 但不能因此回答「结果为空」——取数本身已成功，明细走导出接口。
            export_results = [
                result
                for result in results
                if result.status == "succeeded" and result.step_type == "export"
            ]
            if export_results:
                total_rows = sum(int(result.row_count or 0) for result in export_results)
                return (
                    f"已生成取数结果（{total_rows} 行），完整明细请通过导出下载；"
                    "原始数据行不会出现在对话中。"
                )
        return self._template_answer(question, plan, usable)

    def _build_insights(
        self,
        plan: AnalysisPlan,
        results: list[ExecutionStepResult],
        profile: DatasetProfile,
    ) -> dict[str, Any]:
        """执行后计算异动显著性 / 贡献度排名 / 下钻建议（P2 洞察锚点）。"""
        succeeded = {
            result.step_id: result
            for result in results
            if result.status == "succeeded" and result.rows
        }
        table, _ = profile.resolve_table(plan.table)
        insights: dict[str, Any] = {}
        attribution: AttributionResult | None = None
        for step in plan.steps:
            result = succeeded.get(step.id)
            if result is None:
                continue
            if isinstance(step, AnomalyDetectStep):
                column = _column_of(table, step.metric)
                insights["anomaly"] = self.insight.detect(
                    result,
                    period_count=_period_count_of(column),
                    method=step.method,
                    threshold=step.threshold,
                )
            elif isinstance(step, AttributeStep):
                column = _column_of(table, step.metric)
                attribution = self.insight.attribute(
                    result,
                    metric=step.metric,
                    metric_kind=column.metric_kind if column is not None else "summable",
                    period_count=_period_count_of(column),
                    current=step.current,
                    previous=step.previous,
                    top_k=step.top_k,
                )
                insights["attribution"] = attribution.to_dict()
        if attribution is not None:
            dimensions = self.insight.suggest_drilldown(attribution)
            insights["suggestions"] = [
                f"按{dimension}拆解{attribution.metric}的变化" for dimension in dimensions
            ]
        return insights

    def _template_answer(
        self, question: str, plan: AnalysisPlan, results: list[ExecutionStepResult]
    ) -> str:
        if not results:
            return "分析执行完成，但结果为空。可以放宽筛选条件后重试。"
        final = results[-1]
        columns = final.columns or (list(final.rows[0]) if final.rows else [])
        rows = final.rows
        if final.step_type == "attribute" or ("dimension" in columns and "contribution" in columns):
            return _describe_attribute(columns, rows)
        # anomaly_detect 的结果同时含 change_rate 列，必须先按异动结果描述，
        # 否则会被误当成 compare_period 输出「当期（None）—。」。
        if final.step_type == "anomaly_detect" or "is_anomaly" in columns:
            return _describe_anomaly(columns, rows)
        if final.step_type == "compare_period" or "change_rate" in columns:
            return _describe_compare(columns, rows)
        return _describe_table(question, final, plan)

    # ==================================================================
    # 数据装载 / job 状态机 / SSE
    # ==================================================================
    def _load_session(self, db: Session, user_id: str, session_id: str) -> ChatSession:
        chat = db.get(ChatSession, session_id)
        if chat is None or chat.user_id != user_id:
            raise SessionNotFoundError()
        return chat

    @staticmethod
    def _load_dataset(db: Session, dataset_id: str) -> Dataset:
        dataset = db.get(Dataset, dataset_id)
        if dataset is None:
            raise AppError("数据集不存在或已被删除", code="DATASET_NOT_FOUND", status_code=404)
        if dataset.status != "ready":
            raise AppError("数据集尚未就绪，无法分析", code="DATASET_NOT_READY", status_code=409)
        return dataset

    def _profile_context(self, db: Session, dataset: Dataset, version: int) -> dict[str, Any]:
        profiles = db.scalars(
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
            column_payloads = [dict(column.profile) for column in columns]
            if not column_payloads:
                column_payloads = [
                    {
                        "name": str(column_meta.get("name")),
                        "semantic_type": _fallback_semantic(column_meta),
                        "dtype": str(column_meta.get("dtype") or "string"),
                    }
                    for column_meta in (table.columns or [])
                    if isinstance(column_meta, dict) and column_meta.get("name")
                ]
            tables.append(
                {
                    "name": table.name,
                    "internal_name": table.internal_name,
                    "columns": column_payloads,
                }
            )
        return {"dataset_id": dataset.id, "version": version, "tables": tables}

    def _dataset_artifact(self, dataset: Dataset, version: int) -> DatasetArtifact:
        return DatasetArtifact(
            dataset_id=dataset.id,
            version=version,
            tables=[
                TableArtifact(
                    position=table.position,
                    name=table.name,
                    internal_name=table.internal_name,
                    parquet_path=self.storage.resolve(table.parquet_path),
                    row_count=table.row_count,
                    columns=list(table.columns or []),
                )
                for table in dataset.tables
            ],
        )

    def _recent_history(self, db: Session, session_id: str) -> list[dict[str, str]]:
        messages = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(self.settings.llm_history_turns * 2)
        ).all()
        return [
            {"role": message.role, "content": message.content}
            for message in reversed(messages)
            if message.role in {"user", "assistant"} and message.content
        ]

    @staticmethod
    def _last_user_question(db: Session, session_id: str) -> str:
        message = db.scalar(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id, ChatMessage.role == "user")
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(1)
        )
        return message.content if message is not None else ""

    @staticmethod
    def _create_job(db: Session, chat: ChatSession, plan_record: PlanRecord) -> Job:
        job = Job(
            dataset_id=chat.dataset_id,
            session_id=chat.id,
            kind="plan.execute",
            status="pending",
            payload={"plan_id": plan_record.id},
        )
        db.add(job)
        db.flush()
        return job

    @staticmethod
    def _update_job(db: Session, job_id: str | None, status: str, error: str | None = None) -> None:
        if not job_id:
            return
        job = db.get(Job, job_id)
        if job is None:
            return
        job.status = status
        if error:
            job.error = str(error)[:2000]
        job.updated_at = _now()

    def _submit(self, plan_id: str, job_id: str | None) -> None:
        self.job_manager.run(self.run_plan, plan_id, job_id)

    def _reject_in_background(
        self, db: Session, session_id: str, plan_id: str, message: str
    ) -> None:
        """执行准备阶段就失败：落一条助手消息并让 SSE 明确收尾。"""
        text = f"分析执行失败：{message}"
        db.add(ChatMessage(session_id=session_id, role="assistant", content=text, plan_id=plan_id))
        self.event_bus.publish(
            session_id, "error", {"plan_id": plan_id, "status": "failed", "message": text}
        )
        self._emit_answer(session_id, text)
        self.event_bus.publish(
            session_id, "done", {"plan_id": plan_id, "status": "failed", "notes": [message]}
        )

    def _emit_answer(self, session_id: str, text: str) -> None:
        """把回答按块推成 ``message_delta``（前端感知为流式输出）。"""
        chunk_size = max(8, int(self.settings.llm_answer_stream_chunk))
        if text:
            for index in range(0, len(text), chunk_size):
                self.event_bus.publish(
                    session_id,
                    "message_delta",
                    {"delta": text[index : index + chunk_size]},
                )
        self.event_bus.publish(
            session_id,
            "message_delta",
            {"delta": "", "done": True, "content": text},
        )


# ---------------------------------------------------------------------------
# 模块级工具
# ---------------------------------------------------------------------------


def _execution_cache_key(dataset_id: str, dataset_version: int, plan_digest: str) -> str:
    """结果缓存键：数据集 + 数据集版本 + 可执行计划摘要（架构文档 2.6）。"""
    return f"exec:{dataset_id}:v{dataset_version}:{plan_digest}"


def parse_plan_for_user(data: Any) -> AnalysisPlan:
    """兼容入口：结构错误会被包成可反馈的 ``PlanValidationError``。"""
    from app.domain.execution.plan import parse_plan

    return parse_plan(data)


def _fallback_semantic(column_meta: dict[str, Any]) -> str:
    dtype = str(column_meta.get("dtype") or "")
    if dtype == "datetime" or column_meta.get("temporal_format"):
        return "temporal"
    if dtype in {"int", "float"}:
        return "metric"
    return "text"


def _executable(plan: AnalysisPlan) -> dict[str, Any]:
    """去掉 summary 等展示字段后的可执行计划（结果缓存键不因文案变化而失效）。"""
    data = plan_to_dict(plan)
    for step in data.get("steps") or []:
        if isinstance(step, dict):
            step.pop("summary", None)
    return data


def _step_payloads(plan: AnalysisPlan) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for step in plan.steps:
        item = step.model_dump(mode="json")
        item["summary"] = step_summary(step)
        payloads.append(item)
    return payloads


def _with_share(question: str, result: ExecutionStepResult) -> ExecutionStepResult:
    """「占比/比例」类问题：为单指标聚合结果补一列占比（仅展示层，轨迹保留原始结果）。"""
    if not any(hint in question for hint in ("占比", "比例", "份额", "分布")):
        return result
    columns = list(result.columns)
    if "占比" in columns or len(result.rows) < 2:
        return result
    numeric_columns = [
        column
        for column in columns
        if all(
            isinstance(row.get(column), (int, float)) and not isinstance(row.get(column), bool)
            for row in result.rows
            if row.get(column) is not None
        )
    ]
    if len(numeric_columns) != 1:
        return result
    metric = numeric_columns[0]
    # 均值/比率/最值指标没有可加的总量，占比计算无业务含义。
    if any(metric.endswith(suffix) for suffix in ("_avg", "_max", "_min", "_distinct")):
        return result
    # 截断结果的占比必须基于全量合计（SQL 聚合）；拿不到全量合计时不展示占比，
    # 避免用前 N 行之和算出错误份额。
    aggregate = (result.aggregates or {}).get(metric)
    if aggregate is None and result.truncated:
        return result
    total = aggregate if aggregate is not None else sum(row.get(metric) or 0 for row in result.rows)
    if not total:
        return result
    rows = [{**row, "占比": round((row.get(metric) or 0) / total, 6)} for row in result.rows]
    return dataclasses.replace(result, columns=[*columns, "占比"], rows=rows)


def _result_payload(result: ExecutionStepResult) -> dict[str, Any]:
    return {
        "step_id": result.step_id,
        "step_type": result.step_type,
        "columns": result.columns,
        "rows": result.rows,
        "truncated": result.truncated,
        "status": result.status,
    }


def _brief(exc: Exception) -> str:
    text = getattr(exc, "message", None) or str(exc)
    return text.strip()[:300]


def _plan_covers_condition(plan: AnalysisPlan, expected: FilterCondition) -> bool:
    """计划中是否已有覆盖期望周期的筛选步骤。"""
    return any(
        isinstance(step, FilterStep) and _condition_covers(step.condition, expected)
        for step in plan.steps
    )


def _condition_covers(actual: FilterCondition, expected: FilterCondition) -> bool:
    """判断实际筛选是否等价/覆盖期望的周期筛选（宽松但拒绝无筛选）。"""
    if actual.column != expected.column:
        return False
    actual_value = actual.value
    expected_values: list[str] = []
    if expected.op == "eq":
        expected_values = [str(expected.value)]
    elif expected.op == "in" and isinstance(expected.value, (list, tuple)):
        expected_values = [str(value) for value in expected.value]
    if actual.op == "eq":
        return str(actual_value) in expected_values
    if actual.op == "in" and isinstance(actual_value, (list, tuple)):
        actual_values = {str(value) for value in actual_value}
        return bool(expected_values) and set(expected_values) <= actual_values
    if (
        actual.op == "between"
        and isinstance(actual_value, (list, tuple))
        and len(actual_value) == 2
    ):
        low, high = str(actual_value[0]), str(actual_value[1])
        # 期望本身就是区间（day/周粒度的月份筛选）：只要有同列时间筛选即认为覆盖
        if expected.op == "between":
            return True
        return bool(expected_values) and all(low <= value <= high for value in expected_values)
    return expected.op == "between"


def _validation_feedback(exc: PlanValidationError) -> str:
    # 校验错误的 message 可能内嵌文件列名/取值；只保留结论所需的文本，
    # 去控制字符并限长（完整内容仍以 nonce 数据段形式传给模型）。
    lines = [
        sanitize_untrusted_text(str(item.get("message")), max_chars=240)
        for item in exc.errors[:5]
        if item.get("message")
    ]
    note = (
        "上一次生成的计划未通过校验：\n- "
        + "\n- ".join(lines)
        + "\n请只输出修正后的 JSON 计划，不要解释。"
    )
    return sanitize_untrusted_text(note, max_chars=1200)


def _session_dict(chat: ChatSession) -> dict[str, Any]:
    return {
        "id": chat.id,
        "dataset_id": chat.dataset_id,
        "dataset_version": chat.dataset_version,
        "title": chat.title,
        "preview_enabled": bool(chat.preview_enabled),
        "created_at": _utc_iso(chat.created_at),
        "updated_at": _utc_iso(chat.updated_at),
    }


def _utc_iso(value: Any) -> str:
    from datetime import UTC

    if value is None:
        return ""
    aware = value if getattr(value, "tzinfo", None) is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _now() -> Any:
    from datetime import UTC, datetime

    return datetime.now(UTC)


def _merge_filters(chat: ChatSession, plan: AnalysisPlan) -> None:
    existing = [
        (item.get("column"), item.get("op"), json.dumps(item.get("value"), ensure_ascii=False))
        for item in (chat.filters or [])
        if isinstance(item, dict)
    ]
    merged = list(chat.filters or [])
    for step in plan.steps:
        if isinstance(step, FilterStep):
            conditions = [step.condition]
        elif isinstance(step, DrilldownStep):
            # 下钻步骤自身的 filter 也进入会话 filter 栈，供后续轮次继承
            conditions = list(step.filters)
        else:
            continue
        for condition in conditions:
            key = (
                condition.column,
                condition.op,
                json.dumps(condition.value, ensure_ascii=False),
            )
            if key in existing:
                continue
            existing.append(key)
            merged.append(
                {
                    "column": condition.column,
                    "op": condition.op,
                    "value": condition.value,
                }
            )
    chat.filters = merged


def _merge_metric_context(chat: ChatSession, plan: AnalysisPlan) -> None:
    """把本轮分析的指标写入会话上下文，供下一轮未点名指标时继承。"""
    metric = _plan_metric(plan)
    if metric:
        chat.metric_context = metric


def _plan_metric(plan: AnalysisPlan) -> str | None:
    """从计划中提取本轮分析指标（优先洞察步骤，其次分组聚合）。"""
    for step in plan.steps:
        if isinstance(step, AttributeStep | AnomalyDetectStep | ComparePeriodStep):
            return step.metric
        if isinstance(step, DrilldownStep):
            if step.metric:
                return step.metric
            continue
        if isinstance(step, GroupAggStep):
            for metric in step.metrics:
                if metric.column:
                    return metric.column
    return None


def _format_number(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, float):
            text = f"{value:,.2f}"
            return text.rstrip("0").rstrip(".")
        return f"{value:,}"
    return str(value)


def _format_rate(value: Any) -> str:
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value * 100:.1f}%"


def _display_metric(column: str) -> str:
    """去掉编译器生成的聚合后缀，回答里展示业务指标名（如 收入_sum → 收入）。"""
    for suffix in ("_sum", "_avg", "_count", "_max", "_min", "_distinct"):
        if column.endswith(suffix) and len(column) > len(suffix):
            return column[: -len(suffix)]
    return column


_AGGREGATION_SUFFIXES = ("_sum", "_avg", "_count", "_max", "_min", "_distinct")
_ADDITIVE_FUNCTIONS = {"sum", "count"}
_NON_ADDITIVE_NOTE = {
    "avg": "「平均值」不可加总，本次不展示汇总值",
    "max": "「最大值」不可加总，本次不展示汇总值",
    "min": "「最小值」不可加总，本次不展示汇总值",
    "distinct": "「去重计数」不可加总，本次不展示汇总值",
}


def _metric_function(plan: AnalysisPlan, metric: str) -> str | None:
    """从计划中找出结果列对应的聚合函数（用于判断「合计」口径是否可加）。"""
    for step in plan.steps:
        if not isinstance(step, GroupAggStep):
            continue
        for spec in step.metrics:
            alias = spec.alias or (
                f"{spec.column}_{spec.function}" if spec.column else spec.function
            )
            if alias == metric:
                return spec.function
    for suffix in _AGGREGATION_SUFFIXES:
        if metric.endswith(suffix) and len(metric) > len(suffix):
            return suffix[1:]
    return None


def _result_total(
    result: ExecutionStepResult, metric: str, rows: list[dict[str, Any]]
) -> float | None:
    """指标合计：优先 SQL 聚合（截断后仍可信），否则未截断时按行求和。"""
    aggregate = (result.aggregates or {}).get(metric)
    if aggregate is not None:
        return float(aggregate)
    if result.truncated:
        return None
    return float(sum(row.get(metric) for row in rows if isinstance(row.get(metric), (int, float))))


def _result_total_rows(result: ExecutionStepResult, rows: list[dict[str, Any]]) -> int:
    """真实行数（截断前）；旧轨迹没有 total_rows 时回退 row_count。"""
    total = int(result.total_rows or result.row_count or 0)
    return max(total, len(rows))


def _describe_table(
    question: str,
    result: ExecutionStepResult,
    plan: AnalysisPlan,
) -> str:
    """S1 结果摘要：行数用**真实总数**，合计优先用 SQL 侧聚合。

    执行器只把前 50 行交给展示层；若用 ``len(rows)`` 当总行数、用展示行求和
    当合计，>50 组的分组问数会给出错误的总量与「共 50 行」的假象。
    """
    columns = result.columns or (list(result.rows[0]) if result.rows else [])
    rows = result.rows
    numeric_columns = [
        column
        for column in columns
        if any(
            isinstance(row.get(column), (int, float)) and not isinstance(row.get(column), bool)
            for row in rows
        )
    ]
    category_columns = [column for column in columns if column not in numeric_columns]
    category = category_columns[0] if category_columns else None
    metric = numeric_columns[0] if numeric_columns else None
    if metric is None:
        return f"分析完成，返回 {len(rows)} 行结果（{'、'.join(columns)}）。"
    metric_label = _display_metric(metric)
    function = _metric_function(plan, metric)
    additive = function is None or function in _ADDITIVE_FUNCTIONS
    # 均值/比率/最值/去重计数的「合计」没有业务含义（各行均值求和 ≠ 总体均值），
    # 不展示可加合计，并在口径中明确说明，避免误导。
    total = _result_total(result, metric, rows) if additive else None
    if len(rows) == 1 and category is None:
        return f"「{metric_label}」为 {_format_number(rows[0].get(metric))}。"
    total_rows = _result_total_rows(result, rows)

    wants_share = additive and any(hint in question for hint in ("占比", "比例", "份额", "分布"))
    parts: list[str] = []
    for row in rows[:8]:
        label = _format_number(row.get(category)) if category else "合计"
        value = row.get(metric)
        if wants_share and isinstance(value, (int, float)) and total:
            parts.append(f"{label} {_format_rate(value / total)}")
        else:
            parts.append(f"{label} {_format_number(value)}")
    prefix = f"按「{category}」汇总" if category else "汇总"
    summary = f"{prefix}「{metric_label}」：{'；'.join(parts)}"
    shown = min(len(rows), 8)
    if total_rows > shown:
        summary += f"…（共 {total_rows} 行，已展示前 {shown} 行）"
    if category and total is not None:
        summary += f"。合计 {_format_number(total)}"
        if result.truncated and not result.aggregates:
            summary += "（结果已截断，合计按展示行计算，可能不完整）"
        elif wants_share:
            summary += "，占比按全量合计计算"
    elif category and not additive:
        summary += f"。{_NON_ADDITIVE_NOTE.get(function or '', '该指标不可加总，故不展示合计')}"
    elif result.truncated:
        summary += "。结果已截断，完整合计请通过导出/证据表核对"
    summary += f"。分析口径：{plan_summary(plan)}"
    return summary


def _describe_compare(columns: list[str], rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "对比结果为空。"
    row = rows[0]
    current = row.get("current_value")
    previous = row.get("previous_value")
    delta = row.get("delta")
    rate = row.get("change_rate")
    parts = [f"当期（{row.get('current_period')}）{_format_number(current)}"]
    if previous is not None:
        parts.append(f"上期（{row.get('previous_period')}）{_format_number(previous)}")
    if delta is not None:
        parts.append(f"变化 {_format_number(delta)}")
    if rate is not None:
        parts.append(f"变化率 {_format_rate(rate)}")
    return "；".join(parts) + "。"


def _describe_anomaly(columns: list[str], rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "异动检测结果为空。"
    anomalies = [row for row in rows if row.get("is_anomaly")]
    # 以周期值本身取最新，而不是依赖数组顺序（避免截断/重排后错位）
    latest = max(rows, key=lambda row: str(row.get("period") or ""))
    base = (
        f"最近周期（{latest.get('period')}）{_format_number(latest.get('value'))}，"
        f"环比 {_format_rate(latest.get('change_rate'))}"
    )
    if anomalies:
        names = "、".join(
            str(row.get("period"))
            for row in sorted(anomalies, key=lambda row: str(row.get("period") or ""))[-5:]
        )
        return base + f"；检测到异动周期：{names}（阈值判定见轨迹）。"
    return base + "；按当前阈值未检测到显著异动。"


def _describe_attribute(columns: list[str], rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "贡献度分解结果为空。"
    period_counts = [row.get("period_count") for row in rows if row.get("period_count") is not None]
    effective_periods = max(period_counts) if period_counts else None
    by_dimension: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_dimension.setdefault(str(row.get("dimension") or "维度"), []).append(row)
    if effective_periods is not None and effective_periods < 2:
        # 筛选后只剩一个周期：没有「变化」可言，明确降级为截面值
        lines: list[str] = []
        for dimension, items in by_dimension.items():
            ordered = sorted(
                items, key=lambda item: abs(item.get("current_value") or 0), reverse=True
            )[:3]
            parts = [
                f"{item.get('member')} {_format_number(item.get('current_value'))}"
                for item in ordered
            ]
            lines.append(f"「{dimension}」：" + "；".join(parts))
        return (
            f"筛选范围内仅有 {effective_periods} 个周期，无法构成时间对比；"
            "以下为截面分布（各成员当期值，不是变化贡献）：" + "。".join(lines) + "。"
        )
    lines = []
    for dimension, items in by_dimension.items():
        ordered = sorted(
            items,
            key=lambda item: abs(item.get("delta") or 0),
            reverse=True,
        )[:3]
        parts = []
        for item in ordered:
            delta = item.get("delta") or 0
            contribution = item.get("contribution")
            contribution_text = (
                f"，贡献 {_format_rate(contribution)}" if contribution is not None else ""
            )
            sign = "+" if isinstance(delta, (int, float)) and delta > 0 else ""
            parts.append(f"{item.get('member')} {sign}{_format_number(delta)}{contribution_text}")
        lines.append(f"「{dimension}」：" + "；".join(parts))
    return "贡献度分解（按变化绝对额排序）：" + "。".join(lines) + "。"


# ---------------------------------------------------------------------------
# 导出 / 分享工具
# ---------------------------------------------------------------------------


def _hash_share_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _sheet_label(title: str) -> str:
    return (title or "分析结果").strip()[:60] or "分析结果"


def _export_filename(title: str, extension: str) -> str:
    slug = "".join(ch for ch in str(title or "") if ch.isalnum() or ch in "-_")
    slug = (slug or "dataagent")[:40]
    stamp = _now().strftime("%Y%m%d-%H%M%S")
    return f"dataagent-{slug}-{stamp}.{extension}"


def _share_safe_trace_item(item: dict[str, Any]) -> dict[str, Any]:
    """分享视图的轨迹条目：export（S2 取数）结果行一律剥离，只保留元数据。"""
    if str(item.get("step_type") or "") != "export":
        return item
    summary = dict(item.get("output_summary") or {})
    if not summary.get("rows"):
        return item
    return {
        **item,
        "output_summary": {**summary, "rows": [], "truncated": True},
    }


def _result_from_trace(item: dict[str, Any]) -> ExecutionStepResult:
    """把轨迹条目还原为执行结果（轨迹只存聚合结果摘要，不存原始数据行）。"""
    output = item.get("output_summary") or {}
    return ExecutionStepResult(
        step_id=str(item.get("step_id") or ""),
        sql=str(item.get("sql") or ""),
        rows=list(output.get("rows") or []),
        row_count=int(item.get("row_count") or 0),
        truncated=bool(output.get("truncated")),
        duration_ms=int(item.get("duration_ms") or 0),
        columns=list(output.get("columns") or []),
        status=str(item.get("status") or "succeeded"),
        error=item.get("error"),
        step_type=str(item.get("step_type") or ""),
        total_rows=int(output.get("total_rows") or item.get("row_count") or 0),
        aggregates={
            str(key): float(value)
            for key, value in (output.get("aggregates") or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        },
    )


def plan_preview_from_data(data: dict[str, Any]) -> dict[str, Any]:
    """从已存计划 JSON 生成分享页的只读步骤摘要（不重新编译）。"""
    try:
        plan = parse_plan_for_user(data)
    except Exception:
        steps = data.get("steps") if isinstance(data, dict) else None
        return {
            "table": data.get("table") if isinstance(data, dict) else None,
            "intent": data.get("intent") if isinstance(data, dict) else "query",
            "rationale": data.get("rationale") if isinstance(data, dict) else None,
            "steps": [
                {
                    "id": step.get("id"),
                    "type": step.get("type"),
                    "summary": step.get("summary") or step.get("type"),
                }
                for step in (steps or [])
                if isinstance(step, dict)
            ],
        }
    return plan_preview(plan)


def _column_of(table: Any, name: str) -> Any | None:
    if table is None:
        return None
    column, _ = table.resolve_column(name)
    return column


def _period_count_of(column: Any | None) -> int:
    if column is None:
        return 0
    try:
        return int(column.temporal.get("period_count") or 0)
    except (TypeError, ValueError):
        return 0


def _append_plan_degradation(answer: str, plan: AnalysisPlan) -> str:
    """把计划层面的降级说明写进最终结论（<2 周期 → 截面分析）。"""
    rationale = str(plan.rationale or "")
    if "截面" not in rationale and "缺少历史周期" not in rationale:
        return answer
    note = "该文件缺少历史周期，无法做时间异动，以下为截面分布分析。"
    if note in answer:
        return answer
    return answer.rstrip() + "\n\n> " + note


def _append_insight_summary(answer: str, insights: dict[str, Any]) -> str:
    """在回答后追加确定性的洞察结论（异动双重结论 + 维度重要性排序）。"""
    if not insights:
        return answer
    lines: list[str] = []
    anomaly = insights.get("anomaly")
    if isinstance(anomaly, dict) and anomaly.get("conclusion"):
        lines.append("异动判定：" + str(anomaly["conclusion"]))
    attribution = insights.get("attribution")
    if isinstance(attribution, dict):
        if attribution.get("degraded"):
            lines.append(
                "归因降级：筛选后周期数不足 2 个，已按截面分析处理，未把整期值当作变化贡献。"
            )
        ranking = attribution.get("dimension_ranking") or []
        if ranking:
            parts = []
            for item in ranking[:3]:
                if not isinstance(item, dict):
                    continue
                importance = float(item.get("importance") or 0.0)
                parts.append(
                    f"{item.get('dimension')}（集中度 {importance:.0%}，"
                    f"top 成员 {item.get('top_member')}）"
                )
            if parts:
                lines.append("维度重要性排序：" + " > ".join(parts) + "。")
        notes = [str(note) for note in (attribution.get("notes") or []) if note]
        if notes:
            lines.append("说明：" + "；".join(notes[:3]))
    if not lines:
        return answer
    return answer.rstrip() + "\n\n" + "\n".join(lines)


__all__ = ["OrchestratorServiceImpl", "parse_plan_for_user"]
