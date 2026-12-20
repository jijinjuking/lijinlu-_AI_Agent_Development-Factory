"""
AI Runtime OS — 配置管理
支持 .env 文件 + 环境变量，开发默认用 SQLite
"""
from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- 应用 ----
    app_name: str = "AI Runtime OS"
    version: str = "1.0.0"
    debug: bool = True
    api_prefix: str = "/api/v1"
    cors_origins: str = "http://localhost:5173,http://localhost:5174,http://localhost:5175,http://localhost:5176,http://localhost:5177,http://localhost:5178,tauri://localhost"

    # ---- 数据库 ----
    database_url: str = "sqlite+aiosqlite:///ai_runtime.db"

    # ---- LLM ----
    openai_api_key: str = ""
    openai_base_url: str = ""          # 留空则用 OpenAI 官方；填 DeepSeek/其他兼容地址则走该服务
    anthropic_api_key: str = ""
    anthropic_base_url: str = ""
    ollama_base_url: str = "http://localhost:11434"
    default_llm_provider: str = "openai"   # openai | anthropic | ollama | mock
    default_llm_model: str = "deepseek-v4.1-flash-1214"
    # 单次 LLM HTTP 请求超时（秒）。网关首次加载新模型可能较慢，120s 偏紧
    llm_request_timeout: float = 180.0

    # ---- Redis ----
    redis_url: str = "redis://localhost:6379/0"

    # ---- 执行引擎开关（P0 引入，P3 切流） ----
    # langgraph : 唯一工作流执行引擎（Kernel → Scheduler → LangGraph → TaskFinalizer）
    # legacy    : 旧 AgentExecutor 自研循环（P3 起仅作人工回滚开关，改本配置生效）
    # 注意：LangGraph 失败绝不会在运行时自动回退到 legacy，回滚靠改本配置。
    execution_engine: Literal["legacy", "langgraph"] = "langgraph"

    # ---- Auth / JWT ----
    secret_key: str = "dev-secret-key-change-in-production!"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 7   # 7 天
    refresh_token_expire_days: int = 30

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
