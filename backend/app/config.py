"""应用配置。

所有可调参数通过环境变量（前缀 ``DATAAGENT_``）或 ``.env`` 注入，
默认值针对本地开发，生产通过 docker-compose / 环境变量覆盖。
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全局配置（pydantic-settings）。"""

    model_config = SettingsConfigDict(
        env_prefix="DATAAGENT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- 基础 ----
    app_name: str = "dataagent"
    env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"
    api_prefix: str = "/api"

    # ---- 存储 ----
    database_url: str = "sqlite:///./var/dataagent.db"
    storage_dir: Path = Path("./var/storage")
    # 前端构建产物目录；存在时由后端托管 SPA（单容器部署）
    frontend_dist: Path | None = Path("./static")
    # 测试/本地开发可在启动时自动建表；生产走 alembic upgrade head
    auto_create_tables: bool = True

    # ---- 上传校验 ----
    max_upload_bytes: int = 50 * 1024 * 1024  # 单文件上限 50MB（产品约束）
    allowed_extensions: tuple[str, ...] = (".xlsx", ".csv")

    # ---- 解析 / 画像 ----
    xlsx_parser: Literal["auto", "openpyxl", "calamine"] = "auto"
    infer_sample_rows: int = 10_000  # 类型推断采样行数
    header_scan_rows: int = 20  # 表头识别扫描行数
    profile_full_limit: int = 100_000  # ≤10 万行全量画像
    profile_hybrid_sample: int = 50_000  # >10 万行时额外均匀抽样行数
    max_coercion_failure_ratio: float = 0.2  # 单列强制转换失败率上限，超过则解析失败
    enum_value_limit: int = 50  # 枚举值最多保留 50 个
    categorical_ratio_threshold: float = 0.5  # 基线去重率 ≤ 该值视为类别列

    # ---- 认证 / 会话 ----
    session_cookie_name: str = "dataagent_session"
    session_ttl_seconds: int = 7 * 24 * 3600
    cookie_secure: bool = False
    bcrypt_rounds: int = 12
    # 首次启动引导账号（生产环境请通过环境变量设置强密码）
    bootstrap_email: str | None = None
    bootstrap_password: str | None = None
    bootstrap_display_name: str = "管理员"

    # ---- CORS（本地前后端分离开发） ----
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


def get_settings() -> Settings:
    """返回默认配置实例（测试可自行构造覆盖）。"""
    return Settings()
