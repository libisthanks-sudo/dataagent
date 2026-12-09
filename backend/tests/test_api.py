"""REST API 测试：认证、上传、画像、ACL、错误契约。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import build_settings
from tests.helpers import write_csv, write_sales_workbook


def _upload(client: TestClient, path: Path, *, name: str | None = None):
    with path.open("rb") as handle:
        data = {"name": name} if name is not None else None
        return client.post(
            "/api/datasets",
            files={"file": (path.name, handle, "application/octet-stream")},
            data=data,
        )


def test_login_and_me(auth_client: TestClient) -> None:
    response = auth_client.get("/api/auth/me")
    assert response.status_code == 200
    body = response.json()
    assert body["email"] == "owner@example.com"
    assert body["display_name"] == "Owner"


def test_login_invalid_credentials(client: TestClient, owner) -> None:
    response = client.post(
        "/api/auth/login", json={"email": "owner@example.com", "password": "wrong"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_CREDENTIALS"

    unknown = client.post(
        "/api/auth/login", json={"email": "nobody@example.com", "password": "whatever"}
    )
    assert unknown.status_code == 401


def test_requires_authentication(client: TestClient) -> None:
    response = client.get("/api/auth/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert client.get("/api/datasets").status_code == 401


def test_upload_and_profile_flow(auth_client: TestClient, tmp_path: Path) -> None:
    path = write_sales_workbook(tmp_path / "销售额.xlsx")
    response = _upload(auth_client, path, name="销售数据")
    assert response.status_code == 201, response.text
    body = response.json()

    dataset = body["dataset"]
    assert dataset["name"] == "销售数据"
    assert dataset["original_filename"] == "销售额.xlsx"
    assert dataset["file_type"] == "xlsx"
    assert dataset["status"] == "ready"
    assert dataset["row_count"] == 8
    assert dataset["table_count"] == 1
    assert dataset["tables"][0]["columns"][0]["name"] == "月份"
    assert dataset["parse_report"]["parser"] == "fastexcel"

    profile = body["profile"]
    assert profile["dataset_id"] == dataset["id"]
    columns = {column["name"]: column for column in profile["tables"][0]["columns"]}
    assert columns["收入"]["semantic_type"] == "metric"
    assert columns["区域"]["semantic_type"] == "categorical"
    assert profile["tables"][0]["sample"]["confidence"] == 1.0

    listing = auth_client.get("/api/datasets").json()
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == dataset["id"]

    detail = auth_client.get(f"/api/datasets/{dataset['id']}")
    assert detail.status_code == 200
    assert detail.json()["id"] == dataset["id"]

    fetched_profile = auth_client.get(f"/api/datasets/{dataset['id']}/profile")
    assert fetched_profile.status_code == 200
    assert len(fetched_profile.json()["tables"][0]["columns"]) == 8


def test_upload_csv(auth_client: TestClient, tmp_path: Path) -> None:
    path = write_csv(tmp_path / "销售.csv")
    response = _upload(auth_client, path)
    assert response.status_code == 201, response.text
    dataset = response.json()["dataset"]
    assert dataset["file_type"] == "csv"
    assert dataset["name"] == "销售"
    assert dataset["row_count"] == 3


def test_acl_isolates_datasets(
    auth_client: TestClient, other_client: TestClient, tmp_path: Path
) -> None:
    response = _upload(auth_client, write_sales_workbook(tmp_path / "sales.xlsx"))
    dataset_id = response.json()["dataset"]["id"]

    denied = other_client.get(f"/api/datasets/{dataset_id}")
    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "DATASET_NOT_FOUND"
    assert other_client.get(f"/api/datasets/{dataset_id}/profile").status_code == 404
    assert other_client.delete(f"/api/datasets/{dataset_id}").status_code == 404
    assert other_client.get("/api/datasets").json()["total"] == 0


def test_rejects_bad_extension(auth_client: TestClient) -> None:
    response = auth_client.post(
        "/api/datasets", files={"file": ("notes.txt", b"hello", "text/plain")}
    )
    assert response.status_code == 415
    assert response.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"


def test_rejects_fake_xlsx(auth_client: TestClient) -> None:
    response = auth_client.post(
        "/api/datasets", files={"file": ("fake.xlsx", b"not a zip", "application/octet-stream")}
    )
    assert response.status_code == 415
    assert response.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"


def test_rejects_empty_file(auth_client: TestClient) -> None:
    response = auth_client.post("/api/datasets", files={"file": ("empty.csv", b"", "text/csv")})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BAD_REQUEST"


def test_rejects_too_large_file(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, max_upload_bytes=10)
    app = create_app(settings)
    app.state.auth.create_user("owner@example.com", "Owner", "password123")
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/auth/login",
                json={"email": "owner@example.com", "password": "password123"},
            ).status_code
            == 200
        )
        response = client.post(
            "/api/datasets",
            files={"file": ("big.csv", b"a" * 100, "text/csv")},
        )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"
    uploads = settings.storage_dir / "uploads"
    assert not uploads.exists() or list(uploads.iterdir()) == []


def test_delete_dataset_cleans_storage(auth_client: TestClient, app, tmp_path: Path) -> None:
    response = _upload(auth_client, write_sales_workbook(tmp_path / "sales.xlsx"))
    dataset_id = response.json()["dataset"]["id"]
    dataset_dir = app.state.settings.storage_dir / "datasets" / dataset_id
    assert dataset_dir.exists()

    assert auth_client.delete(f"/api/datasets/{dataset_id}").status_code == 204
    assert auth_client.get(f"/api/datasets/{dataset_id}").status_code == 404
    assert not dataset_dir.exists()


def test_logout_revokes_session(auth_client: TestClient) -> None:
    assert auth_client.post("/api/auth/logout").status_code == 204
    assert auth_client.get("/api/auth/me").status_code == 401


def test_error_envelope_has_request_id(client: TestClient) -> None:
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404
    body = response.json()["error"]
    assert body["code"] == "NOT_FOUND"
    assert body["request_id"]
    assert response.headers.get("X-Request-ID")


def test_validation_error_envelope(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"email": "x"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_health(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_missing_dataset_hides_existence(auth_client: TestClient) -> None:
    response = auth_client.get("/api/datasets/does-not-exist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "DATASET_NOT_FOUND"


def test_api_404_kept_as_json_with_static_mount(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>dataagent</title>", encoding="utf-8")
    settings = build_settings(tmp_path, frontend_dist=dist)
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/api/unknown/path")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"
        assert client.get("/").status_code == 200
