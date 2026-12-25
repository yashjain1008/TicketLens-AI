"""
Application Configuration (12-Factor App Standard)
==================================================
Library: `pydantic-settings`
Why we use it:
  1. Loads environment variables (`.env` locally, real env vars in cloud/Docker).
  2. Fails FAST at startup if a required secret is missing or malformed—better
     to crash on boot than fail silently on a customer request.
  3. `SecretStr` masks API keys automatically so they never leak in logs or
     exception tracebacks.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # Ignore unrelated OS environment variables
    )

    # --- Secrets ---
    gemini_api_key: SecretStr = Field(..., description="Google AI Studio API key")
    app_api_key: SecretStr = Field(..., description="Client key required in X-API-Key header")

    # --- LLM Settings ---
    # Keeping the model name configurable lets you A/B test or upgrade models via env vars.
    gemini_model: str = Field(default="gemini-4-hydrogen", min_length=3)
    gemini_timeout_seconds: int = Field(default=30, ge=5, le=120)

    # --- Runtime, Security & Scalability Controls ---
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Caps simultaneous in-flight Gemini calls per worker (backpressure protection)
    max_concurrent_llm_calls: int = Field(default=10, ge=1, le=100)

    # Rejects oversized payloads BEFORE JSON parsing (prevents memory exhaustion DoS)
    max_request_body_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)

    # Per-IP sliding-window rate limit
    rate_limit_requests: int = Field(default=20, ge=1, le=10_000)
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)

    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000", "http://127.0.0.1:3000"]
    )

    @field_validator("gemini_api_key", "app_api_key")
    @classmethod
    def reject_placeholder_secrets(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw or raw.startswith("replace_with_"):
            raise ValueError(
                "Secret is empty or still set to the .env.example placeholder. "
                "Update your .env file with real credentials."
            )
        return SecretStr(raw)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    Singleton accessor cached with `lru_cache`.
    Avoids re-reading `.env` from disk on every HTTP request.
    In unit tests, call `get_settings.cache_clear()` after changing env vars.
    """
    return Settings()  # type: ignore[call-arg]