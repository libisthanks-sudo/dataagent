"""P3 复核：结果缓存键与 TTL（架构文档 2.6）。"""

from __future__ import annotations

from app.domain.orchestrator.service import _execution_cache_key


def test_cache_key_includes_dataset_version_and_plan_digest() -> None:
    key = _execution_cache_key("dataset-1", 1, "plan-abc")
    assert key == _execution_cache_key("dataset-1", 1, "plan-abc")
    # 数据集版本变化必须产生新键（锁定快照语义，禁止串用旧结果）
    assert key != _execution_cache_key("dataset-1", 2, "plan-abc")
    # 不同数据集 / 不同计划同样不共享缓存
    assert key != _execution_cache_key("dataset-2", 1, "plan-abc")
    assert key != _execution_cache_key("dataset-1", 1, "plan-def")


def test_platform_cache_honors_ttl(app) -> None:
    platform = app.state.platform
    platform.cache_set("p3:plain", {"value": 1})
    assert platform.cache_get("p3:plain") == {"value": 1}

    platform.cache_set("p3:expired", {"value": 2}, ttl_seconds=0)
    assert platform.cache_get("p3:expired") is None

    platform.cache_set("p3:ttl", {"value": 3}, ttl_seconds=3600)
    assert platform.cache_get("p3:ttl") == {"value": 3}
