"""会话 / 问数路由：创建会话、发消息、计划确认、SSE 事件流、推导轨迹。

契约见 docs/api.md 第 4 节（P1 实现）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, StreamingResponse

from app.api.deps import CurrentUser, DbSession, Platform, load_accessible_dataset
from app.api.schemas import (
    CapabilitiesOut,
    ExportRequest,
    MessageCreatedOut,
    MessageCreateRequest,
    PlanConfirmOut,
    PlanConfirmRequest,
    SessionCreateRequest,
    SessionDetailOut,
    SessionOut,
    SessionUpdateRequest,
    ShareCreateOut,
    TemplateRunOut,
    TemplatesOut,
    TraceOut,
)
from app.errors import SessionNotFoundError
from app.jobs.events import format_sse
from app.models.entities import ChatSession

router = APIRouter(prefix="/sessions", tags=["sessions"])

_SSE_KEEPALIVE_SECONDS = 20.0
_SSE_MAX_DURATION_SECONDS = 15 * 60


@router.post("", response_model=SessionOut, status_code=201, summary="创建会话（锁定数据集版本）")
def create_session(
    payload: SessionCreateRequest,
    request: Request,
    session: DbSession,
    user: CurrentUser,
    platform: Platform,
) -> dict[str, Any]:
    dataset = load_accessible_dataset(payload.dataset_id, session, user, platform)
    return request.app.state.orchestrator.create_session(user, dataset, payload.title)


@router.get("/{session_id}", response_model=SessionDetailOut, summary="会话详情（含消息）")
def get_session(
    session_id: str,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    return request.app.state.orchestrator.session_payload(user, session_id)


@router.patch("/{session_id}", response_model=SessionOut, summary="更新会话设置（预览开关）")
def update_session(
    session_id: str,
    payload: SessionUpdateRequest,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    return request.app.state.orchestrator.update_session(
        user, session_id, preview_enabled=payload.preview_enabled
    )


@router.post(
    "/{session_id}/messages",
    response_model=MessageCreatedOut,
    status_code=202,
    summary="发送消息：返回待确认计划，或直接开始执行",
)
async def create_message(
    session_id: str,
    payload: MessageCreateRequest,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    orchestrator = request.app.state.orchestrator
    # 计划生成可能包含 LLM 调用：放到线程池，避免阻塞事件循环
    return await asyncio.to_thread(orchestrator.on_user_message, user, session_id, payload.text)


@router.post(
    "/{session_id}/plans/{plan_id}/confirm",
    response_model=PlanConfirmOut,
    status_code=202,
    summary="确认 / 修改分析计划（确认后转 SSE 推送执行事件）",
)
async def confirm_plan(
    session_id: str,
    plan_id: str,
    payload: PlanConfirmRequest,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    orchestrator = request.app.state.orchestrator
    return await asyncio.to_thread(
        orchestrator.confirm_plan,
        user,
        session_id,
        plan_id,
        approved=payload.approved,
        steps=payload.steps,
    )


@router.get("/{session_id}/trace", response_model=TraceOut, summary="推导轨迹（逐步骤可审计）")
def get_trace(
    session_id: str,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    chat = _assert_session_owner(session, user.id, session_id)
    return {
        "session_id": chat.id,
        "dataset_version": chat.dataset_version,
        "items": request.app.state.trust.list_trace(chat.id),
    }


@router.get(
    "/{session_id}/capabilities",
    response_model=CapabilitiesOut,
    summary="LLM 能力与当前交互模式（assistant / guided）",
)
def get_capabilities(
    session_id: str,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    return request.app.state.orchestrator.capabilities(user, session_id)


@router.get(
    "/{session_id}/templates",
    response_model=TemplatesOut,
    summary="引导式问题模板（LLM 断供时的确定性入口）",
)
def list_templates(
    session_id: str,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    return request.app.state.orchestrator.list_templates(user, session_id)


@router.post(
    "/{session_id}/templates/{template_id}",
    response_model=TemplateRunOut,
    status_code=202,
    summary="执行引导式模板：模板直接映射为分析计划，全链路不经 LLM",
)
async def run_template(
    session_id: str,
    template_id: str,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    orchestrator = request.app.state.orchestrator
    return await asyncio.to_thread(orchestrator.run_template, user, session_id, template_id)


@router.post(
    "/{session_id}/export",
    summary="导出分析结果（xlsx / png 文件流）",
    response_class=FileResponse,
)
def export_session(
    session_id: str,
    payload: ExportRequest,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> FileResponse:
    _assert_session_owner(session, user.id, session_id)
    path, filename = request.app.state.orchestrator.export_session(
        user, session_id, export_format=payload.format, step_id=payload.step_id
    )
    media_type = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if payload.format == "xlsx"
        else "image/png"
    )
    return FileResponse(path, filename=filename, media_type=media_type)


@router.post(
    "/{session_id}/share",
    response_model=ShareCreateOut,
    status_code=201,
    summary="生成只读分享链接（回放视图）",
)
def create_share(
    session_id: str,
    request: Request,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    _assert_session_owner(session, user.id, session_id)
    return request.app.state.orchestrator.create_share(user, session_id)


@router.get("/{session_id}/stream", summary="SSE：执行事件与回答流")
def stream_events(
    session_id: str,
    request: Request,
    user: CurrentUser,
    last_event_id: int | None = None,
) -> StreamingResponse:
    session_factory = request.app.state.session_factory
    with session_factory() as db:  # type: ignore[union-attr]
        chat = db.get(ChatSession, session_id)
        if chat is None or chat.user_id != user.id:
            raise SessionNotFoundError()

    header_value = request.headers.get("last-event-id")
    if last_event_id is None and header_value:
        try:
            last_event_id = int(header_value)
        except ValueError:
            last_event_id = None
    after_seq = max(0, last_event_id or 0)
    bus = request.app.state.event_bus

    def event_stream() -> Iterator[str]:
        # 立即送出首字节，满足「对话首字节 P95 < 2s」的感知要求
        yield ": connected\n\n"
        cursor = after_seq
        deadline = time.monotonic() + _SSE_MAX_DURATION_SECONDS
        while time.monotonic() < deadline:
            events = bus.wait(session_id, cursor, timeout=_SSE_KEEPALIVE_SECONDS)
            if not events:
                yield ": keepalive\n\n"
                continue
            for event in events:
                yield format_sse(event)
                cursor = int(event["seq"])
                if event["type"] == "done":
                    return

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _assert_session_owner(session: Any, user_id: str, session_id: str) -> ChatSession:
    chat = session.get(ChatSession, session_id)
    if chat is None or chat.user_id != user_id:
        raise SessionNotFoundError()
    return chat


__all__ = ["router"]
