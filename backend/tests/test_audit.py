"""P3 审计补全：写操作全覆盖、append-only、摘要不落数据原文。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.domain.orchestrator import OrchestratorServiceImpl
from app.jobs.pool import JobManager
from app.models.entities import AuditLog, Dataset


def _orchestrator(app) -> OrchestratorServiceImpl:
    orchestrator: OrchestratorServiceImpl = app.state.orchestrator
    # 同步执行，避免事件循环让断言不确定
    orchestrator.job_manager = JobManager()
    return orchestrator


def _owner(app):
    user = app.state.auth.authenticate("owner@example.com", "password123")
    assert user is not None
    return user


def _dataset(app, dataset_id: str) -> Dataset:
    with app.state.session_factory() as db:
        dataset = db.get(Dataset, dataset_id)
        assert dataset is not None
        return dataset


def _actions(app) -> list[str]:
    with app.state.session_factory() as db:
        return [
            row.action
            for row in db.scalars(select(AuditLog).order_by(AuditLog.created_at, AuditLog.id))
        ]


def test_audit_covers_all_user_write_operations(app, sales_dataset) -> None:
    orchestrator = _orchestrator(app)
    user = _owner(app)
    session = orchestrator.create_session(user, _dataset(app, sales_dataset["id"]), None)
    session_id = session["id"]

    orchestrator.update_session(user, session_id, preview_enabled=False)
    orchestrator.update_session(user, session_id, preview_enabled=True)

    first = orchestrator.on_user_message(user, session_id, "各区域收入")
    assert first["plan"] is not None
    orchestrator.confirm_plan(user, session_id, first["plan"]["id"], approved=True)

    cancelled = orchestrator.on_user_message(user, session_id, "各渠道收入")
    orchestrator.confirm_plan(user, session_id, cancelled["plan"]["id"], approved=False)

    orchestrator.run_template(user, session_id, "overview_total")
    orchestrator.export_session(user, session_id, export_format="xlsx")
    orchestrator.create_share(user, session_id)

    actions = _actions(app)
    assert {
        "auth.login",  # 测试夹具登录
        "dataset.upload",
        "session.create",
        "session.update",
        "session.message",
        "plan.confirm",
        "plan.cancel",
        "session.template_run",
        "session.export",
        "session.share",
    } <= set(actions)


def test_audit_log_is_append_only(app, owner) -> None:
    app.state.platform.audit(user_id=owner.id, action="test.append_only", summary={"k": 1})

    # ORM 层拦截
    with app.state.session_factory() as db:
        row = db.scalars(select(AuditLog).where(AuditLog.action == "test.append_only")).one()
        row.summary = {"k": 2}
        with pytest.raises(RuntimeError):
            db.commit()
        db.rollback()

    # 数据库触发器拦截（绕过 ORM 的原始 SQL）
    with pytest.raises(IntegrityError), app.state.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE audit_logs SET action = 'tampered'")
    with pytest.raises(IntegrityError), app.state.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM audit_logs")

    with app.state.session_factory() as db:
        row = db.scalars(select(AuditLog).where(AuditLog.action == "test.append_only")).one()
        assert row.summary == {"k": 1}


def test_audit_summary_never_contains_raw_data(auth_client, app, tmp_path: Path) -> None:
    sentinel = "SENTINEL_RAW_7731"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "敏感数据"
    worksheet.append(["月份", "客户", "收入"])
    worksheet.append(["2026-01", sentinel, 1234.5])
    path = tmp_path / "audit-raw.xlsx"
    workbook.save(path)

    with path.open("rb") as handle:
        created = auth_client.post(
            "/api/datasets",
            files={"file": (path.name, handle, "application/octet-stream")},
        )
    assert created.status_code == 201, created.text
    dataset_id = created.json()["dataset"]["id"]

    deleted = auth_client.delete(f"/api/datasets/{dataset_id}")
    assert deleted.status_code == 204, deleted.text

    with app.state.session_factory() as db:
        summaries: list[dict[str, Any]] = [
            row.summary or {} for row in db.scalars(select(AuditLog)).all()
        ]
    assert summaries, "审计表应有记录"
    serialized = json.dumps(summaries, ensure_ascii=False)
    assert sentinel not in serialized
    assert "1234.5" not in serialized
    with app.state.session_factory() as db:
        actions = [row.action for row in db.scalars(select(AuditLog)).all()]
    assert "dataset.upload" in actions
    assert "dataset.delete" in actions
