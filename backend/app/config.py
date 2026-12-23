from __future__ import annotations

from functools import lru_cache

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

    # Real LLM providers (keys come ONLY from environment variables)
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_fast_model: str = "llama-3.1-8b-instant"
    groq_quality_model: str = "llama-3.3-70b-versatile"

    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_fast_model: str = "gemini-2.0-flash"
    gemini_quality_model: str = "gemini-2.5-flash"

    request_timeout_sec: float = 30.0
    usd_to_inr: float = 84.0

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith("postgresql")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
