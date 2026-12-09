"""测试夹具。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.ingestion import IngestionServiceImpl
from app.domain.semantics import SemanticsServiceImpl
from app.main import create_app
from app.storage.local import LocalStorage
from tests.helpers import write_sales_workbook


def build_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "database_url": f"sqlite:///{tmp_path}/test.db",
        "storage_dir": tmp_path / "storage",
        "frontend_dist": None,
        "auto_create_tables": True,
        "env": "test",
        "bcrypt_rounds": 4,
        # 与生产默认一致（auto → fastexcel 列式快速路径），保证 API 级用例覆盖主路径
        "xlsx_parser": "auto",
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


@pytest.fixture
def app(settings: Settings):
    return create_app(settings)


@pytest.fixture
def client(app) -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def owner(app):
    return app.state.auth.create_user("owner@example.com", "Owner", "password123")


@pytest.fixture
def other_user(app):
    return app.state.auth.create_user("other@example.com", "Other", "password123")


@pytest.fixture
def auth_client(app, owner) -> TestClient:
    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/auth/login",
            json={"email": "owner@example.com", "password": "password123"},
        )
        assert response.status_code == 200, response.text
        yield test_client


@pytest.fixture
def other_client(app, other_user) -> TestClient:
    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/auth/login",
            json={"email": "other@example.com", "password": "password123"},
        )
        assert response.status_code == 200, response.text
        yield test_client


@pytest.fixture
def pipeline(settings: Settings):
    """（storage, ingestion, semantics）三元组，用于领域层集成测试。"""
    storage = LocalStorage(settings.storage_dir)
    semantics = SemanticsServiceImpl(settings)
    ingestion = IngestionServiceImpl(storage, semantics, settings)
    return storage, ingestion, semantics


@pytest.fixture
def sales_dataset(auth_client: TestClient, tmp_path: Path) -> dict[str, Any]:
    """登录后上传销售样例，返回 Dataset 响应字典（P1 会话测试复用）。"""
    path = write_sales_workbook(tmp_path / "销售额.xlsx")
    with path.open("rb") as handle:
        response = auth_client.post(
            "/api/datasets",
            files={"file": (path.name, handle, "application/octet-stream")},
        )
    assert response.status_code == 201, response.text
    return response.json()["dataset"]


@pytest.fixture
def single_period_dataset(auth_client: TestClient, tmp_path: Path) -> dict[str, Any]:
    """只有 1 个历史周期的销售样例（洞察降级夹具）。"""
    from tests.helpers import write_single_period_workbook

    path = write_single_period_workbook(tmp_path / "单周期.xlsx")
    with path.open("rb") as handle:
        response = auth_client.post(
            "/api/datasets",
            files={"file": (path.name, handle, "application/octet-stream")},
        )
    assert response.status_code == 201, response.text
    return response.json()["dataset"]
