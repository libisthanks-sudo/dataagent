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
import json
import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain.execution.plan import (
    AnalysisPlan,
    FilterStep,
    plan_hash,
    plan_preview,
    plan_summary,
    plan_to_dict,
    step_summary,
)
from app.domain.execution.profile import DatasetProfile, build_dataset_profile
from app.domain.interfaces import (
    DatasetArtifact,
    ExecutionService,
    ExecutionStepResult,
    LLMProvider,
    PlatformService,
    PresentationService,
    StorageService,
    TableArtifact,
    TrustService,
    UserIdentity,
)
from app.domain.orchestrator.context import ContextBuilder
from app.domain.orchestrator.templates import TemplatePlanner
from app.errors import (
    AppError,
    ConflictError,
    PlanGenerationError,
    PlanValidationError,
    SessionNotFoundError,
)
from app.jobs.events import SessionEventBus
from app.jobs.pool import JobManager
from app.llm.base import LLMError
from app.models.entities import (
    ChatMessage,
    ChatSession,
    ColumnProfile,
    Dataset,
    Job,
    PlanRecord,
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


class OrchestratorServiceImpl:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        storage: StorageService,
        execution: ExecutionService,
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
        self.trust = trust
        self.presentation = presentation
        self.platform = platform
        self.event_bus = event_bus
        self.llm = llm
        self.job_manager = job_manager or JobManager()
        self.context_builder = ContextBuilder(settings)
        self.template_planner = TemplatePlanner(settings)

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
    # 用户消息 → 计划（预览确认 / 直接执行）
    # ==================================================================
    def on_user_message(self, user: UserIdentity, session_id: str, text: str) -> dict[str, Any]:
        content = str(text or "").strip()
        if not content:
            raise AppError("消息内容不能为空", code="BAD_REQUEST", status_code=400)
        if len(content) > 2000:
            raise AppError("问题过长（上限 2000 字）", code="BAD_REQUEST", status_code=400)

        with self.session_factory() as db:  # type: Session
            chat = self._load_session(db, user.id, session_id)
            dataset = self._load_dataset(db, chat.dataset_id)
            profile_dict = self._profile_context(db, dataset, chat.dataset_version)
            profile = build_dataset_profile(profile_dict)
            history = self._recent_history(db, chat.id)
            filters = list(chat.filters or [])

            user_message = ChatMessage(session_id=chat.id, role="user", content=content)
            db.add(user_message)
            db.flush()

            plan, degraded, notes = self._generate_plan(
                content, profile, profile_dict, history, filters
            )
            plan_data = plan_to_dict(plan)
            compiled = self.execution.compile(plan_data, profile_dict)
            preview = self.trust.preview_policy(chat.id, plan_data)
            status = "pending_confirmation" if preview else "confirmed"
            plan_record = PlanRecord(
                session_id=chat.id,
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
                        session_id=chat.id,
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

        self.event_bus.publish(
            chat.id,
            "plan_ready",
            {
                "id": plan_record.id,
                "status": status,
                "message_id": user_message.id,
                "degraded": degraded,
                "notes": notes,
                **plan_preview(plan, compiled),
            },
        )
        # 本次执行事件的起点：客户端从这个序号之后接入 SSE，避免重放上一轮事件
        # （上一轮的 done 会让新连接立即关闭，多轮对话因此失效）。
        stream_from = self.event_bus.current_seq(chat.id)
        if not preview:
            self._submit(plan_record.id, job_id)
        return {
            "message_id": user_message.id,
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
            db.commit()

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

        failed = [result for result in results if result.status in {"failed", "timeout"}]
        if failed:
            self._finish_partial(plan_id, job_id, session_id, question, plan, results, failed)
            return
        self._finish_success(plan_id, job_id, session_id, question, plan, results)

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
            cache_key = f"exec:{dataset.id}:v{chat.dataset_version}:{plan_hash(_executable(plan))}"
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
            self.event_bus.publish(
                session_id,
                "result",
                {
                    "step_id": display.step_id,
                    "columns": display.columns,
                    "rows": [
                        [row.get(column) for column in display.columns] for row in display.rows
                    ],
                    "total_rows": display.row_count,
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
            trace_result = (
                result
                if result.step_type in _RESULT_STEP_TYPES
                else dataclasses.replace(result, rows=[])
            )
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
    ) -> None:
        final = next((result for result in reversed(results) if result.status == "succeeded"), None)
        chart = self.presentation.to_chart_spec(final) if final is not None and final.rows else None
        if chart is not None and final is not None:
            self.event_bus.publish(
                session_id,
                "charts",
                {"step_id": final.step_id, "chart": chart},
            )

        notes: list[str] = []
        answer = self._compose_answer(question, plan, results, notes)

        with self.session_factory() as db:  # type: Session
            plan_record = db.get(PlanRecord, plan_id)
            chat = db.get(ChatSession, session_id)
            if plan_record is not None:
                plan_record.status = "succeeded"
                plan_record.updated_at = _now()
            if chat is not None:
                _merge_filters(chat, plan)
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
        if succeeded:
            answer = self._compose_answer(question, plan, succeeded, notes)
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
    ) -> tuple[AnalysisPlan, bool, list[str]]:
        notes: list[str] = []
        if self.llm is not None:
            try:
                plan = self._llm_plan(question, profile, profile_dict, history, filters)
                return plan, False, notes
            except (LLMError, PlanValidationError, PlanGenerationError) as exc:
                logger.warning("LLM 计划生成失败，降级模板：%s", _brief(exc))
                notes.append("LLM 计划生成不可用，已切换到规则模板：" + _brief(exc))
                try:
                    template = self.template_planner.build(question, profile, filters)
                    self.execution.validate(plan_to_dict(template.plan), profile_dict)
                    notes.extend(template.notes)
                    return template.plan, True, notes
                except PlanValidationError as template_exc:
                    raise PlanGenerationError(
                        f"计划生成与模板降级均失败：{_brief(template_exc)}"
                    ) from template_exc
                except PlanGenerationError:
                    raise
        template = self.template_planner.build(question, profile, filters)
        self.execution.validate(plan_to_dict(template.plan), profile_dict)
        notes.extend(template.notes)
        return template.plan, False, notes

    def _llm_plan(
        self,
        question: str,
        profile: DatasetProfile,
        profile_dict: dict[str, Any],
        history: list[dict[str, str]],
        filters: list[dict[str, Any]],
    ) -> AnalysisPlan:
        assert self.llm is not None
        messages = self.context_builder.plan_messages(
            dataset=profile, question=question, filters=filters, history=history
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
                )
            response = self.llm.complete(
                messages, json_schema=AnalysisPlan.model_json_schema(), budget=budget
            )
            try:
                plan = parse_plan_for_user(response)
                self.execution.validate(plan_to_dict(plan), profile_dict)
                return plan
            except PlanValidationError as exc:
                if attempts >= self.settings.llm_plan_repair_attempts:
                    raise
                attempts += 1
                repair_note = _validation_feedback(exc)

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
        if self.llm is not None and usable:
            try:
                messages = self.context_builder.answer_messages(
                    question=question,
                    plan_summary=plan_summary(plan),
                    results=[_result_payload(result) for result in usable],
                    notes=notes,
                )
                text = self.llm.complete_text(
                    messages,
                    budget={
                        "input_tokens": self.settings.llm_input_token_budget,
                        "output_tokens": self.settings.llm_output_token_budget,
                    },
                )
                if text and text.strip():
                    return text.strip()
            except LLMError as exc:
                logger.warning("LLM 结论合成失败，使用规则摘要：%s", _brief(exc))
                notes.append("LLM 回答合成失败，已使用规则摘要")
        return self._template_answer(question, plan, usable)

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
        if final.step_type == "compare_period" or "change_rate" in columns:
            return _describe_compare(columns, rows)
        if final.step_type == "anomaly_detect" or "is_anomaly" in columns:
            return _describe_anomaly(columns, rows)
        return _describe_table(question, columns, rows, plan)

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
    total = sum(row.get(metric) or 0 for row in result.rows)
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


def _validation_feedback(exc: PlanValidationError) -> str:
    lines = [str(item.get("message")) for item in exc.errors[:5] if item.get("message")]
    return (
        "上一次生成的计划未通过校验：\n- "
        + "\n- ".join(lines)
        + "\n请只输出修正后的 JSON 计划，不要解释。"
    )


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
        if not isinstance(step, FilterStep):
            continue
        key = (
            step.condition.column,
            step.condition.op,
            json.dumps(step.condition.value, ensure_ascii=False),
        )
        if key in existing:
            continue
        existing.append(key)
        merged.append(
            {
                "column": step.condition.column,
                "op": step.condition.op,
                "value": step.condition.value,
            }
        )
    chat.filters = merged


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


def _describe_table(
    question: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    plan: AnalysisPlan,
) -> str:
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
    total = sum(row.get(metric) for row in rows if isinstance(row.get(metric), (int, float)))
    if len(rows) == 1 and category is None:
        return f"「{metric_label}」为 {_format_number(rows[0].get(metric))}。"

    wants_share = any(hint in question for hint in ("占比", "比例", "份额", "分布"))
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
    if len(rows) > 8:
        summary += f"…（共 {len(rows)} 行，已展示前 8 行）"
    if category and total:
        summary += f"。合计 {_format_number(total)}"
        if wants_share:
            summary += "，占比按各行合计计算"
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
    latest = rows[-1]
    base = (
        f"最近周期（{latest.get('period')}）{_format_number(latest.get('value'))}，"
        f"环比 {_format_rate(latest.get('change_rate'))}"
    )
    if anomalies:
        names = "、".join(str(row.get("period")) for row in anomalies[-5:])
        return base + f"；检测到异动周期：{names}（阈值判定见轨迹）。"
    return base + "；按当前阈值未检测到显著异动。"


def _describe_attribute(columns: list[str], rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "贡献度分解结果为空。"
    by_dimension: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_dimension.setdefault(str(row.get("dimension") or "维度"), []).append(row)
    lines: list[str] = []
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


__all__ = ["OrchestratorServiceImpl", "parse_plan_for_user"]
