"""P3 全量自检：产品 spec 第 5 节三条 MVP 验收标准。

1. 5 分钟内完成首次可信问答；
2. 典型异动归因分钟级出结论（含证据、图表、轨迹可回看、分享回放）；
3. 问数结果可抽查核对（与源数据独立复算一致）。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from app.domain.orchestrator import OrchestratorServiceImpl
from app.jobs.pool import JobManager
from app.models.entities import ChatMessage, Dataset
from tests.helpers import SALES_ROWS, write_attribution_workbook


def _orchestrator(app) -> OrchestratorServiceImpl:
    orchestrator: OrchestratorServiceImpl = app.state.orchestrator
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


def _start(app, dataset: dict[str, Any]):
    orchestrator = _orchestrator(app)
    user = _owner(app)
    session = orchestrator.create_session(user, _dataset(app, dataset["id"]), None)
    return orchestrator, user, session


def _last_answer(app, session_id: str) -> str:
    with app.state.session_factory() as db:
        from sqlalchemy import select

        message = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id, ChatMessage.role == "assistant")
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        ).first()
        return message.content if message is not None else ""


def test_mvp_1_first_trustworthy_qa_within_five_minutes(app, sales_dataset) -> None:
    """上传 → 提问 → 预览 → 执行 → 回答 + 图表 + 轨迹，全流程 5 分钟内。"""
    started = time.perf_counter()
    orchestrator, user, session = _start(app, sales_dataset)

    planned = orchestrator.on_user_message(user, session["id"], "上月各渠道收入占比")
    assert planned["plan"] is not None
    assert planned["plan"]["status"] == "pending_confirmation"
    assert planned["plan"]["steps"], "预览必须给出中文步骤列表"

    confirmed = orchestrator.confirm_plan(user, session["id"], planned["plan"]["id"], approved=True)
    assert confirmed["status"] == "executing"

    events = app.state.event_bus.replay(session["id"])
    assert events[-1]["type"] == "done"
    assert events[-1]["data"]["status"] == "succeeded"
    assert any(event["type"] == "charts" for event in events)

    trace = app.state.trust.list_trace(session["id"])
    assert trace and all(item["status"] == "succeeded" for item in trace)

    answer = _last_answer(app, session["id"])
    assert "电商" in answer  # 直接回答问题，而不是泛泛而谈

    elapsed = time.perf_counter() - started
    assert elapsed < 300, f"首次可信问答耗时 {elapsed:.1f}s，超过 5 分钟验收线"


def test_mvp_2_attribution_with_evidence_charts_and_replay(
    app, auth_client, tmp_path: Path
) -> None:
    """典型「为什么降了」：分钟级结论 + 证据表 + 瀑布图 + 轨迹 + 分享回放。"""
    path = write_attribution_workbook(tmp_path / "归因自检.xlsx")
    with path.open("rb") as handle:
        uploaded = auth_client.post(
            "/api/datasets",
            files={"file": (path.name, handle, "application/octet-stream")},
        )
    assert uploaded.status_code == 201, uploaded.text
    dataset = uploaded.json()["dataset"]

    started = time.perf_counter()
    orchestrator, user, session = _start(app, dataset)
    planned = orchestrator.on_user_message(user, session["id"], "为什么收入下降了")
    assert planned["plan"] is not None
    orchestrator.confirm_plan(user, session["id"], planned["plan"]["id"], approved=True)

    events = app.state.event_bus.replay(session["id"])
    done = events[-1]
    assert done["type"] == "done" and done["data"]["status"] == "succeeded"
    insights = done["data"]["insights"]
    attribution = insights["attribution"]
    assert attribution["contributors"], "必须有贡献度拆解明细（证据）"
    assert attribution["dimension_ranking"], "必须有维度重要性排序"
    assert done["data"]["suggestions"], "必须给出下钻建议"

    charts = [event["data"]["chart"] for event in events if event["type"] == "charts"]
    assert charts and charts[-1]["type"] == "waterfall", "必须输出贡献瀑布图"

    trace = app.state.trust.list_trace(session["id"])
    attribute_steps = [item for item in trace if item["step_type"] == "attribute"]
    assert attribute_steps and attribute_steps[-1]["output_summary"]["rows"], "证据表必须可回看"

    exported, _filename = orchestrator.export_session(user, session["id"], export_format="xlsx")
    assert exported.is_file() and exported.stat().st_size > 0

    share = orchestrator.create_share(user, session["id"])
    replay_payload = orchestrator.share_payload(share["token"])
    assert replay_payload["replay"]["verified"] is True, "分享回放必须对锁定快照确定性重执行"

    elapsed = time.perf_counter() - started
    assert elapsed < 60, f"归因端到端耗时 {elapsed:.1f}s，超过分钟级验收线"


def test_mvp_3_query_results_are_spot_checkable(app, sales_dataset) -> None:
    """问数结果可抽查核对：与源数据独立复算逐项一致。"""
    orchestrator, user, session = _start(app, sales_dataset)
    planned = orchestrator.on_user_message(user, session["id"], "各区域收入")
    orchestrator.confirm_plan(user, session["id"], planned["plan"]["id"], approved=True)

    trace = app.state.trust.list_trace(session["id"])
    group_steps = [item for item in trace if item["step_type"] == "group_agg"]
    assert group_steps, "问数结果应包含聚合步骤"
    rows = group_steps[-1]["output_summary"]["rows"]
    metric_column = next(column for column in rows[0] if column.startswith("收入"))
    actual = {row["区域"]: float(row[metric_column]) for row in rows}

    expected: dict[str, float] = {}
    for _month, region, _channel, _product, revenue, _orders, _price, _margin in SALES_ROWS:
        expected[region] = expected.get(region, 0.0) + float(revenue)

    assert set(actual) == set(expected)
    for region, value in expected.items():
        assert actual[region] == pytest.approx(value, abs=1e-6), f"{region} 复算不一致"
