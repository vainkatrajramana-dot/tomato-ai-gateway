from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Loads settings from environment variables or a local .env file."""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    app_name: str = "Tomato AI Platform"

    database_url: str = "sqlite+aiosqlite:///./tomato.db"
    redis_url: str = "memory://"

    # Real LLM providers (keys come ONLY from environment variables)
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_fast_model: str = "openai/gpt-oss-20b"
    groq_quality_model: str = "openai/gpt-oss-120b"

    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_fast_model: str = "gemini-3.5-flash-lite"
    gemini_quality_model: str = "gemini-3.8-flash"
    gemini_embedding_model: str = "gemini-embedding-2"

    # M4 Semantic Cache
    semantic_cache_enabled: bool = True
    semantic_cache_threshold: float = Field(default=0.92, ge=0.0, le=1.0)
    semantic_cache_ttl_seconds: int = Field(default=300, ge=1)

    # M2 Resilience & Circuit Breaker
    request_timeout_sec: float = 30.0
    max_retries_per_provider: int = 1
    circuit_breaker_failure_threshold: int = 4
    circuit_breaker_window_sec: int = 30
    circuit_breaker_cooldown_sec: int = 30
    circuit_breaker_half_open_probes: int = 2

    # Required automated eval test hooks (POST /api/eval/team, GET /api/eval/providers)
    enable_eval_hooks: bool = True

    # M7 Dashboard credentials (set locally and in Render Environment Variables)
    dashboard_password: str = ""
    dashboard_view_password: str = ""

    usd_to_inr: float = 84.0

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith("postgresql")

    @property
    def uses_redis(self) -> bool:
        return bool(self.redis_url) and not self.redis_url.startswith("memory://")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
