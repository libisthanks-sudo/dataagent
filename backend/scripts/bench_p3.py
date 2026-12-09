"""P3 压测：20 并发 / 50 万行文件，无超时死锁（架构文档 5.1 P3 / 5.2 SLO）。

覆盖：

1. 上传解析（≤ 50MB，50 万行）P95 < 5s；
2. 20 并发分析（同一 50 万行数据集，各自会话）P95 < 30s，无失败/死锁；
3. 慢查询触发单步超时（默认 30s，压测用 1s 注入）→ 明确降级、进程不卡死。

用法::

    python scripts/bench_p3.py --rows 500000 --concurrency 20
    python scripts/bench_p3.py --json-out /tmp/p3-bench.json

退出码：全部 SLO 通过为 0，否则为 1。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.execution import ExecutionServiceImpl
from app.main import create_app
from app.models.entities import Dataset, PlanRecord

REGIONS = ["华东", "华南", "华北", "西南", "东北"]
CHANNELS = ["电商", "线下", "分销", "直营"]
PRODUCTS = [f"产品{index:02d}" for index in range(20)]
EMAIL = "p3-bench@example.com"
PASSWORD = "bench-password-123"


def generate_csv(path: Path, rows: int) -> None:
    """生成 50 万行销售 CSV（确定性随机，便于重复压测对比）。"""
    rng = random.Random(42)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write("月份,区域,渠道,产品,收入,订单数\n")
        for index in range(rows):
            revenue = round(rng.uniform(100, 50000), 2)
            handle.write(
                f"2026-{index % 12 + 1:02d},{REGIONS[index % len(REGIONS)]},"
                f"{CHANNELS[index % len(CHANNELS)]},{PRODUCTS[index % len(PRODUCTS)]},"
                f"{revenue},{rng.randint(1, 500)}\n"
            )


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return round(ordered[index], 3)


def _round_all(values: list[float]) -> list[float]:
    return [round(value, 3) for value in values]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=500_000, help="文件行数（默认 50 万）")
    parser.add_argument("--concurrency", type=int, default=20, help="并发分析数（默认 20）")
    parser.add_argument("--upload-runs", type=int, default=3, help="上传解析计时次数")
    parser.add_argument("--json-out", type=Path, default=None, help="输出 JSON 结果文件")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="dataagent-p3-"))
    source = workdir / "bench.csv"
    started = time.perf_counter()
    generate_csv(source, args.rows)
    generate_seconds = round(time.perf_counter() - started, 2)
    size_mb = round(source.stat().st_size / 1024 / 1024, 2)

    settings = Settings(
        database_url=f"sqlite:///{workdir}/bench.db",
        storage_dir=workdir / "storage",
        frontend_dist=None,
        env="test",
        auto_create_tables=True,
        step_timeout_seconds=30.0,
    )
    app = create_app(settings)
    app.state.auth.create_user(EMAIL, "压测账号", PASSWORD)
    user = app.state.auth.authenticate(EMAIL, PASSWORD)
    assert user is not None
    orchestrator = app.state.orchestrator
    # 不上 TestClient 上下文管理器：不绑定事件循环，job 同步执行，便于精确计时
    client = TestClient(app)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert login.status_code == 200, login.text

    # ---- 1. 上传解析 P95 -------------------------------------------------
    upload_latencies: list[float] = []
    dataset_id = ""
    for _ in range(max(1, args.upload_runs)):
        with source.open("rb") as handle:
            begin = time.perf_counter()
            response = client.post(
                "/api/datasets",
                files={"file": (source.name, handle, "application/octet-stream")},
            )
            upload_latencies.append(time.perf_counter() - begin)
        assert response.status_code == 201, response.text
        dataset_id = response.json()["dataset"]["id"]
    upload_p95 = p95(upload_latencies)

    # ---- 2. 20 并发分析 --------------------------------------------------
    with app.state.session_factory() as db:
        dataset = db.get(Dataset, dataset_id)
        assert dataset is not None
        session_ids = [
            orchestrator.create_session(user, dataset, f"压测 {index}")["id"]
            for index in range(args.concurrency)
        ]

    def run_analysis(session_id: str) -> dict[str, Any]:
        begin = time.perf_counter()
        planned = orchestrator.on_user_message(user, session_id, "各渠道收入")
        plan_id = planned["plan"]["id"]
        orchestrator.confirm_plan(user, session_id, plan_id, approved=True)
        with app.state.session_factory() as db:
            plan = db.get(PlanRecord, plan_id)
            status = plan.status if plan is not None else "missing"
        return {"latency": time.perf_counter() - begin, "status": status}

    analysis_started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [pool.submit(run_analysis, session_id) for session_id in session_ids]
        outcomes = [future.result(timeout=180) for future in futures]
    analysis_wall = time.perf_counter() - analysis_started
    analysis_latencies = [outcome["latency"] for outcome in outcomes]
    failures = [outcome for outcome in outcomes if outcome["status"] != "succeeded"]
    analysis_p95 = p95(analysis_latencies)

    # ---- 3. 超时降级（1s 注入） -----------------------------------------
    timeout_settings = settings.model_copy(update={"step_timeout_seconds": 1.0})
    slow_service = ExecutionServiceImpl(timeout_settings)
    with app.state.session_factory() as db:
        dataset = db.get(Dataset, dataset_id)
        assert dataset is not None
        artifact = orchestrator._dataset_artifact(dataset, dataset.version)
    slow_sql = 'SELECT sum(a."收入" * b."收入") FROM "table_1" a CROSS JOIN "table_1" b'
    timeout_begin = time.perf_counter()
    slow_result = slow_service.execute(
        [slow_sql], artifact, step_ids=["slow"], step_types=["group_agg"]
    )[0]
    timeout_seconds = round(time.perf_counter() - timeout_begin, 3)

    payload: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file": {
            "rows": args.rows,
            "size_mb": size_mb,
            "generate_seconds": generate_seconds,
            "path": str(source),
        },
        "upload": {
            "runs": _round_all(upload_latencies),
            "p95_seconds": upload_p95,
            "slo_5s": upload_p95 < 5.0,
        },
        "analysis": {
            "concurrency": args.concurrency,
            "rows": args.rows,
            "runs": _round_all(analysis_latencies),
            "p95_seconds": analysis_p95,
            "wall_seconds": round(analysis_wall, 3),
            "statuses": {
                status: sum(1 for item in outcomes if item["status"] == status)
                for status in {item["status"] for item in outcomes}
            },
            "failures": len(failures),
            "slo_30s": analysis_p95 < 30.0 and not failures,
            "deadlock": False,
        },
        "timeout_degradation": {
            "status": slow_result.status,
            "error": slow_result.error,
            "elapsed_seconds": timeout_seconds,
            "pass": slow_result.status == "timeout" and timeout_seconds < 10,
        },
    }
    payload["pass"] = bool(
        payload["upload"]["slo_5s"]
        and payload["analysis"]["slo_30s"]
        and payload["timeout_degradation"]["pass"]
    )

    if args.json_out is not None:
        args.json_out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    print(
        f"文件 {size_mb}MB / {args.rows} 行（生成 {generate_seconds}s）\n"
        f"上传解析：{payload['upload']['runs']}s，P95 {upload_p95}s "
        f"（SLO<5s：{'PASS' if payload['upload']['slo_5s'] else 'FAIL'}）\n"
        f"并发分析：{args.concurrency} 并发，P95 {analysis_p95}s，"
        f"失败 {len(failures)}，墙钟 {analysis_wall:.2f}s "
        f"（SLO<30s/无死锁：{'PASS' if payload['analysis']['slo_30s'] else 'FAIL'}）\n"
        f"超时降级：status={slow_result.status}，耗时 {timeout_seconds}s "
        f"（{'PASS' if payload['timeout_degradation']['pass'] else 'FAIL'}）\n"
        f"总体：{'PASS' if payload['pass'] else 'FAIL'}"
    )
    if args.json_out is not None:
        print(f"JSON 已写入 {args.json_out}")
    return 0 if payload["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
