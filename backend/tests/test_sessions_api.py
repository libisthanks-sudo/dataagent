"""会话 / 问数 REST + SSE 契约测试（docs/api.md 第 4 节）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient


def _create_session(
    client: TestClient, dataset_id: str, title: str | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"dataset_id": dataset_id}
    if title is not None:
        payload["title"] = title
    response = client.post("/api/sessions", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _read_events(
    client: TestClient,
    session_id: str,
    *,
    last_event_id: int | None = None,
    max_events: int = 200,
) -> list[dict[str, Any]]:
    headers = {"Last-Event-ID": str(last_event_id)} if last_event_id is not None else None
    events: list[dict[str, Any]] = []
    with client.stream("GET", f"/api/sessions/{session_id}/stream", headers=headers) as response:
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        event_type: str | None = None
        event_id: int | None = None
        data_lines: list[str] = []
        for line in response.iter_lines():
            if line.startswith("event:"):
                event_type = line.split(":", 1)[1].strip()
            elif line.startswith("id:"):
                event_id = int(line.split(":", 1)[1].strip())
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
            elif line == "":
                if event_type is not None:
                    payload = json.loads(data_lines[0]) if data_lines else {}
                    events.append({"type": event_type, "id": event_id, "data": payload})
                    event_type = None
                    event_id = None
                    data_lines = []
                if events and events[-1]["type"] == "done":
                    break
            if len(events) >= max_events:  # pragma: no cover - 防御死循环
                break
    return events


def test_full_preview_execute_stream_trace_flow(
    auth_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    session = _create_session(auth_client, sales_dataset["id"], "华东销售分析")
    assert session["dataset_version"] == sales_dataset["version"]
    assert session["preview_enabled"] is True

    response = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "上月各渠道收入占比"}
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["plan"]["status"] == "pending_confirmation"
    assert [step["type"] for step in body["plan"]["steps"]] == ["filter", "group_agg", "sort"]
    assert all(step["sql"] for step in body["plan"]["steps"])  # 预览可展开 SQL
    plan_id = body["plan"]["id"]

    confirmed = auth_client.post(
        f"/api/sessions/{session['id']}/plans/{plan_id}/confirm", json={"approved": True}
    )
    assert confirmed.status_code == 202, confirmed.text
    assert confirmed.json()["status"] == "executing"

    events = _read_events(auth_client, session["id"])
    types = [event["type"] for event in events]
    for expected in (
        "plan_ready",
        "step_started",
        "step_done",
        "result",
        "charts",
        "message_delta",
        "done",
    ):
        assert expected in types, types
    assert types[-1] == "done"
    assert events[-1]["data"]["status"] == "succeeded"

    result_events = [event for event in events if event["type"] == "result"]
    final_result = result_events[-1]["data"]
    assert final_result["columns"] == ["渠道", "收入_sum", "占比"]
    assert final_result["rows"][0][:2] == ["电商", 10100.0]
    assert final_result["rows"][0][2] == 0.612121
    assert final_result["rows"][1][:2] == ["线下", 6400.0]

    trace = auth_client.get(f"/api/sessions/{session['id']}/trace")
    assert trace.status_code == 200
    items = trace.json()["items"]
    assert [item["step_type"] for item in items] == ["filter", "group_agg", "sort"]
    assert all(item["status"] == "succeeded" for item in items)
    assert items[0]["sql"].lstrip().startswith("WITH")
    assert items[0]["dataset_version"] == session["dataset_version"]
    # 聚合步骤保留结果摘要；filter/sort 只保留行数（不落原始数据行）
    assert items[1]["output_summary"]["rows"]
    assert items[0]["output_summary"]["rows"] == []
    assert items[2]["output_summary"]["rows"] == []

    detail = auth_client.get(f"/api/sessions/{session['id']}")
    assert detail.status_code == 200
    roles = [message["role"] for message in detail.json()["messages"]]
    assert roles == ["user", "assistant", "assistant"]
    assert "电商" in detail.json()["messages"][-1]["content"]


def test_preview_switch_off_executes_without_confirmation(
    auth_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    session = _create_session(auth_client, sales_dataset["id"])
    patched = auth_client.patch(f"/api/sessions/{session['id']}", json={"preview_enabled": False})
    assert patched.status_code == 200
    assert patched.json()["preview_enabled"] is False

    response = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["plan"] is None
    assert body["job_id"]
    assert isinstance(body["stream_from"], int)

    events = _read_events(auth_client, session["id"], last_event_id=body["stream_from"])
    assert events[-1]["type"] == "done"
    assert events[-1]["data"]["status"] == "succeeded"
    trace = auth_client.get(f"/api/sessions/{session['id']}/trace").json()["items"]
    assert trace and trace[-1]["step_type"] == "sort"


def test_cancel_preview_plan(auth_client: TestClient, sales_dataset: dict[str, Any]) -> None:
    session = _create_session(auth_client, sales_dataset["id"])
    body = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
    ).json()
    response = auth_client.post(
        f"/api/sessions/{session['id']}/plans/{body['plan']['id']}/confirm",
        json={"approved": False},
    )
    assert response.status_code == 202
    assert response.json()["status"] == "cancelled"
    events = _read_events(auth_client, session["id"])
    assert events[-1]["type"] == "done"
    assert events[-1]["data"]["status"] == "cancelled"
    assert auth_client.get(f"/api/sessions/{session['id']}/trace").json()["items"] == []


def test_confirm_with_invalid_steps_returns_plan_invalid(
    auth_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    session = _create_session(auth_client, sales_dataset["id"])
    body = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
    ).json()
    response = auth_client.post(
        f"/api/sessions/{session['id']}/plans/{body['plan']['id']}/confirm",
        json={
            "approved": True,
            "steps": [
                {
                    "id": "step_1",
                    "type": "group_agg",
                    "dimensions": ["城市"],
                    "metrics": [{"column": "收入", "function": "sum"}],
                }
            ],
        },
    )
    assert response.status_code == 422
    payload = response.json()["error"]
    assert payload["code"] == "PLAN_INVALID"
    assert payload["details"]["errors"][0]["code"] == "UNKNOWN_COLUMN"


def test_sessions_are_private_to_owner(
    auth_client: TestClient, other_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    session = _create_session(auth_client, sales_dataset["id"])
    assert (
        other_client.post("/api/sessions", json={"dataset_id": sales_dataset["id"]}).json()[
            "error"
        ]["code"]
        == "DATASET_NOT_FOUND"
    )
    assert other_client.get(f"/api/sessions/{session['id']}").status_code == 404
    assert other_client.get(f"/api/sessions/{session['id']}/trace").status_code == 404
    assert (
        other_client.post(
            f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
        ).status_code
        == 404
    )


def test_sse_resumes_after_last_event_id(
    auth_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    session = _create_session(auth_client, sales_dataset["id"])
    body = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
    ).json()
    auth_client.post(
        f"/api/sessions/{session['id']}/plans/{body['plan']['id']}/confirm",
        json={"approved": True},
    )
    events = _read_events(auth_client, session["id"])
    assert len(events) >= 2
    anchor = events[1]["id"]
    resumed = _read_events(auth_client, session["id"], last_event_id=anchor)
    assert resumed
    assert all(event["id"] > anchor for event in resumed)
    assert resumed[-1]["type"] == "done"


def test_stream_from_skips_previous_done_for_second_query(
    auth_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    """回归：同一会话第二轮必须只收到本轮事件，不能被上一轮 done 提前关闭。"""
    session = _create_session(auth_client, sales_dataset["id"])
    first = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
    ).json()
    first_confirm = auth_client.post(
        f"/api/sessions/{session['id']}/plans/{first['plan']['id']}/confirm",
        json={"approved": True},
    ).json()
    assert isinstance(first_confirm["stream_from"], int)
    first_events = _read_events(
        auth_client, session["id"], last_event_id=first_confirm["stream_from"]
    )
    assert first_events and first_events[-1]["type"] == "done"

    second = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各渠道收入"}
    ).json()
    assert isinstance(second["stream_from"], int)
    second_confirm = auth_client.post(
        f"/api/sessions/{session['id']}/plans/{second['plan']['id']}/confirm",
        json={"approved": True},
    ).json()
    assert isinstance(second_confirm["stream_from"], int)

    second_events = _read_events(
        auth_client, session["id"], last_event_id=second_confirm["stream_from"]
    )
    assert second_events, "第二轮没有任何事件（疑似被上一轮 done 提前关闭）"
    assert second_events[-1]["type"] == "done"
    assert second_events[-1]["data"]["plan_id"] == second["plan"]["id"]
    done_plan_ids = {
        event["data"].get("plan_id") for event in second_events if event["type"] == "done"
    }
    assert done_plan_ids == {second["plan"]["id"]}


# ---------------------------------------------------------------------------
# P2：引导式模板 / 导出 / 分享回放
# ---------------------------------------------------------------------------


def test_guided_templates_and_template_run_api(
    auth_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    session = _create_session(auth_client, sales_dataset["id"])
    capabilities = auth_client.get(f"/api/sessions/{session['id']}/capabilities")
    assert capabilities.status_code == 200, capabilities.text
    assert capabilities.json()["mode"] == "guided"
    assert capabilities.json()["llm_available"] is False

    templates = auth_client.get(f"/api/sessions/{session['id']}/templates")
    assert templates.status_code == 200, templates.text
    payload = templates.json()
    assert payload["mode"] == "guided"
    ids = {item["id"] for item in payload["templates"]}
    assert {"overview_total", "by_dimension", "period_compare", "anomaly_attribution"} <= ids

    run = auth_client.post(f"/api/sessions/{session['id']}/templates/overview_total")
    assert run.status_code == 202, run.text
    body = run.json()
    assert body["template_id"] == "overview_total"
    assert body["plan"]["status"] == "pending_confirmation"
    confirmed = auth_client.post(
        f"/api/sessions/{session['id']}/plans/{body['plan']['id']}/confirm",
        json={"approved": True},
    )
    assert confirmed.status_code == 202, confirmed.text
    events = _read_events(auth_client, session["id"])
    assert events[-1]["type"] == "done"
    assert events[-1]["data"]["status"] == "succeeded"


def test_export_xlsx_and_png_files(auth_client: TestClient, sales_dataset: dict[str, Any]) -> None:
    session = _create_session(auth_client, sales_dataset["id"])
    body = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
    ).json()
    auth_client.post(
        f"/api/sessions/{session['id']}/plans/{body['plan']['id']}/confirm",
        json={"approved": True},
    )
    _read_events(auth_client, session["id"])

    xlsx = auth_client.post(f"/api/sessions/{session['id']}/export", json={"format": "xlsx"})
    assert xlsx.status_code == 200, xlsx.text
    assert xlsx.content[:2] == b"PK"  # xlsx = zip
    assert "attachment" in xlsx.headers["content-disposition"]

    png = auth_client.post(f"/api/sessions/{session['id']}/export", json={"format": "png"})
    assert png.status_code == 200, png.text
    assert png.headers["content-type"] == "image/png"
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_share_link_and_public_replay(
    auth_client: TestClient, sales_dataset: dict[str, Any]
) -> None:
    session = _create_session(auth_client, sales_dataset["id"], "华东销售分析")
    body = auth_client.post(
        f"/api/sessions/{session['id']}/messages", json={"text": "各区域收入"}
    ).json()
    auth_client.post(
        f"/api/sessions/{session['id']}/plans/{body['plan']['id']}/confirm",
        json={"approved": True},
    )
    _read_events(auth_client, session["id"])

    created = auth_client.post(f"/api/sessions/{session['id']}/share")
    assert created.status_code == 201, created.text
    share = created.json()
    assert share["token"].startswith("sh_")
    assert share["url"] == f"/share/{share['token']}"

    # 只读数据面不要求登录（能力 token 即授权）
    anonymous = TestClient(auth_client.app)
    data = anonymous.get(f"/api/share/{share['token']}")
    assert data.status_code == 200, data.text
    payload = data.json()
    assert payload["dataset"]["version"] == session["dataset_version"]
    assert payload["session"]["title"] == "华东销售分析"
    assert payload["messages"]
    assert payload["trace"]
    assert payload["replay"]["available"] is True
    assert payload["replay"]["verified"] is True
    assert any(item["step_type"] == "group_agg" for item in payload["replay"]["results"])

    view = anonymous.get(f"/share/{share['token']}")
    assert view.status_code == 200, view.text
    assert view.json()["token"] == share["token"]

    assert anonymous.get("/api/share/sh_invalid").status_code == 404
