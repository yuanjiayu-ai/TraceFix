"""Application configuration powered by pydantic-settings."""

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central configuration loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "TraceFix Agent Runtime"
    dev_in_memory_mode: bool = True

    # PostgreSQL & Redis
    database_url: str = (
        "postgresql+asyncpg://tracefix:tracefix_dev_password@localhost:5432/tracefix"
    )
    db_pool_size: int = 10
    db_max_overflow: int = 20
    redis_url: str = "redis://localhost:6379/0"

    # 滑动窗口限流配置
    rate_limit_requests: int = 10
    rate_limit_window_seconds: int = 60

    # Docker 沙箱池配置
    sandbox_pool_size: int = 4
    sandbox_cold_start_mode: bool = False
    sandbox_image: str = "tracefix-sandbox:latest"
    sandbox_cpu_limit: float = 1.0
    sandbox_mem_limit: str = "512m"
    sandbox_network_disabled: bool = True
    sandbox_exec_timeout: int = 60

    # LLM 网关配置
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_primary_model: str = "deepseek-chat"
    llm_fallback_model: str = "deepseek-reasoner"
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 2

    # 安全边界配置（非开发模式试点时启用）
    # 逗号分隔的 "token:user_id" 映射；非空时必须通过 Authorization: Bearer <token> 鉴权
    api_auth_tokens: str = ""
    # 逗号分隔的服务端授权仓库根目录；非空时拒绝访问目录外的 repo_local_path
    allowed_repo_roots: str = ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cache settings instance to avoid repeated .env disk reads per request."""
    return Settings()
