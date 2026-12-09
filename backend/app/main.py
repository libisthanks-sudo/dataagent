"""FastAPI 应用入口与装配。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import update
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import __version__, models  # noqa: F401  (注册 ORM 元数据)
from app.api.routes import auth as auth_routes
from app.api.routes import datasets as dataset_routes
from app.api.routes import health as health_routes
from app.api.routes import sessions as session_routes
from app.api.routes import share as share_routes
from app.config import Settings, get_settings
from app.db import (
    Base,
    build_engine,
    build_session_factory,
    install_audit_guards,
    prepare_database_dir,
)
from app.domain.execution import ExecutionServiceImpl
from app.domain.ingestion.service import IngestionServiceImpl
from app.domain.insight import InsightServiceImpl
from app.domain.orchestrator import OrchestratorServiceImpl
from app.domain.platform import LocalAuthProvider, PlatformServiceImpl
from app.domain.presentation import PresentationServiceImpl
from app.domain.semantics import SemanticsServiceImpl
from app.domain.trust import TrustServiceImpl
from app.errors import AppError, ConflictError
from app.jobs import JobManager, SessionEventBus
from app.llm import create_llm_provider
from app.models.entities import Job, PlanRecord
from app.storage.local import LocalStorage

logger = logging.getLogger("dataagent")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    prepare_database_dir(settings.database_url)
    settings.storage_dir.mkdir(parents=True, exist_ok=True)

    engine = build_engine(settings.database_url)
    session_factory = build_session_factory(engine)
    if settings.auto_create_tables:
        Base.metadata.create_all(engine)
    install_audit_guards(engine)

    storage = LocalStorage(settings.storage_dir)
    semantics = SemanticsServiceImpl(settings)
    auth_provider = LocalAuthProvider(session_factory, settings)
    platform = PlatformServiceImpl(session_factory)
    ingestion = IngestionServiceImpl(storage, semantics, settings)

    # ---- P1：执行 / 可信 / 呈现 / 编排 / LLM / 任务池；P2：洞察 ----
    execution = ExecutionServiceImpl(settings)
    insight = InsightServiceImpl(settings)
    trust = TrustServiceImpl(session_factory)
    presentation = PresentationServiceImpl()
    event_bus = SessionEventBus()
    job_manager = JobManager()
    llm_provider = create_llm_provider(settings)
    orchestrator = OrchestratorServiceImpl(
        settings=settings,
        session_factory=session_factory,
        storage=storage,
        execution=execution,
        insight=insight,
        trust=trust,
        presentation=presentation,
        platform=platform,
        event_bus=event_bus,
        llm=llm_provider,
        job_manager=job_manager,
    )
    _ensure_bootstrap_user(auth_provider, settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        job_manager.bind_loop(asyncio.get_running_loop())
        _recover_interrupted_jobs(session_factory)
        # LLM 熔断后的定时探测（仅在配置了 LLM 时启动）
        orchestrator.start_llm_probe_loop()
        try:
            yield
        finally:
            orchestrator.stop_llm_probe_loop()

    app = FastAPI(
        title="dataagent API",
        version=__version__,
        description="对话式 Excel 分析助手 —— REST 契约见 docs/api.md",
        docs_url=f"{settings.api_prefix}/docs",
        redoc_url=None,
        openapi_url=f"{settings.api_prefix}/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.storage = storage
    app.state.semantics = semantics
    app.state.auth = auth_provider
    app.state.platform = platform
    app.state.ingestion = ingestion
    app.state.execution = execution
    app.state.insight = insight
    app.state.trust = trust
    app.state.presentation = presentation
    app.state.event_bus = event_bus
    app.state.job_manager = job_manager
    app.state.llm = llm_provider
    app.state.orchestrator = orchestrator

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def request_context(request: Request, call_next: Any) -> Any:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id
        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "%s %s -> %s %.0fms request_id=%s",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
            request_id,
        )
        return response

    prefix = settings.api_prefix
    app.include_router(health_routes.router)
    app.include_router(auth_routes.router, prefix=prefix)
    app.include_router(dataset_routes.router, prefix=prefix)
    app.include_router(session_routes.router, prefix=prefix)
    # 分享：API 数据面（/api/share/...）+ 非 /api 的只读视图（/share/{token}）
    app.include_router(share_routes.api_router, prefix=prefix)
    app.include_router(share_routes.public_router)

    @app.api_route(
        f"{prefix}/{{rest:path}}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    def api_not_found(rest: str) -> None:
        """未匹配的 API 路径返回 JSON 错误信封（不被 SPA 静态托管吞掉）。"""
        raise AppError(f"接口不存在：{prefix}/{rest}", code="NOT_FOUND", status_code=404)

    _register_exception_handlers(app)

    if settings.frontend_dist is not None:
        dist = Path(settings.frontend_dist)
        if dist.is_dir():
            app.mount("/", StaticFiles(directory=str(dist), html=True), name="spa")
            logger.info("SPA 静态资源已挂载：%s", dist)
        elif settings.env == "prod":
            logger.warning("前端构建产物不存在：%s", dist)

    return app


def _recover_interrupted_jobs(session_factory: Any) -> None:
    """进程重启后把未完成的 job / plan 标记为 failed（架构文档 2.9）。"""
    try:
        with session_factory() as session:
            session.execute(
                update(Job)
                .where(Job.status.in_(["pending", "running"]))
                .values(status="failed", error="服务重启导致任务中断，请重新发送问题")
            )
            session.execute(
                update(PlanRecord)
                .where(PlanRecord.status.in_(["confirmed", "running"]))
                .values(status="failed")
            )
            session.commit()
    except Exception:  # pragma: no cover - 启动恢复失败不阻塞服务
        logger.exception("恢复中断任务失败")


def _ensure_bootstrap_user(auth_provider: LocalAuthProvider, settings: Settings) -> None:
    if not settings.bootstrap_email or not settings.bootstrap_password:
        return
    try:
        user = auth_provider.create_user(
            settings.bootstrap_email,
            settings.bootstrap_display_name,
            settings.bootstrap_password,
        )
        logger.info("已创建引导账号：%s", user.email)
    except ConflictError:
        logger.info("引导账号已存在：%s", settings.bootstrap_email)


def _error_payload(
    request: Request,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
            "request_id": getattr(request.state, "request_id", None),
        }
    }


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(request, exc.code, exc.message, exc.details),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=_error_payload(
                request,
                "VALIDATION_ERROR",
                "请求参数不合法",
                {"errors": jsonable_encoder(exc.errors())},
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(request, code, str(exc.detail)),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未处理异常 request_id=%s", getattr(request.state, "request_id", "?"))
        return JSONResponse(
            status_code=500,
            content=_error_payload(request, "INTERNAL_ERROR", "服务器内部错误"),
        )


app = create_app()
