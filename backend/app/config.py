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
    # auto：优先 fastexcel（calamine Rust 内核，Arrow 列式，高密度大文件最快），
    # 缺失时回退 calamine，再回退 openpyxl。
    xlsx_parser: Literal["auto", "fastexcel", "openpyxl", "calamine"] = "auto"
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

    # ---- 执行 / 结果 ----
    step_timeout_seconds: float = 30.0  # 单步骤超时（架构文档 2.9）
    result_max_rows: int = 50  # 进入上下文/响应的最大行数
    result_max_columns: int = 10  # 最大列数
    result_float_decimals: int = 6  # 数值保留的有效小数位
    export_max_rows: int = 50_000  # export 步骤单次取数上限
    cache_ttl_seconds: int = 3600  # 执行结果缓存 TTL
    max_plan_steps: int = 20  # 计划步骤数上限（攻击面约束）

    # ---- 洞察 / 异动检测（架构文档 2.4） ----
    anomaly_ratio_threshold: float = 0.05  # 环比变化率阈值（默认 5%，可配置 5–10%）
    anomaly_zscore_threshold: float = 2.0  # z-score 显著性阈值（标准差倍数）
    anomaly_mad_threshold: float = 3.5  # 稳健 MAD 显著性阈值（修正 z 分数）
    anomaly_significance_min_periods: int = 8  # ≥8 个周期才做显著性判定
    attribution_top_k: int = 5  # 单维度贡献成员默认 top_k

    # ---- LLM（OpenAI 兼容协议；未配置 api_key 时走引导式模板降级） ----
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str | None = None
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 60.0
    llm_input_token_budget: int = 16_000  # 输入 ≤ 16K（架构文档 2.6）
    llm_output_token_budget: int = 4_096  # 输出 ≤ 4K
    llm_profile_token_budget: int = 3_000  # 画像压缩上限
    llm_result_token_budget: int = 4_000  # 中间结果压缩上限
    llm_history_turns: int = 6  # 最多保留的历史轮次
    llm_temperature: float = 0.1
    llm_plan_repair_attempts: int = 1  # 校验失败反馈 LLM 做一次修订（架构文档 2.3）
    llm_answer_stream_chunk: int = 48  # 本地降级回答的伪流式分片长度
    # LLM 加固（架构文档 2.9）：瞬时故障重试 1 次；连续失败熔断后切换引导式模板，
    # 冷却期结束由后台探测线程定时探测，成功后自动切回对话模式（P3）
    llm_retry_attempts: int = 1
    llm_circuit_failures: int = 2
    llm_circuit_cooldown_seconds: int = 60
    llm_probe_interval_seconds: float = 30.0

    # ---- CORS（本地前后端分离开发） ----
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


def get_settings() -> Settings:
    """返回默认配置实例（测试可自行构造覆盖）。"""
    return Settings()
