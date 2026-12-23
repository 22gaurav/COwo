"""Application settings. Every value comes from the environment; defaults are the ₹0 local setup."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_ADMIN_SECRETS = {"", "change-me", "local-admin-secret"}
REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(REPO_ROOT / ".env"), ".env"), extra="ignore", env_ignore_empty=True
    )

    # --- runtime ---
    env: Literal["local", "production"] = "local"
    deploy_target: Literal["local", "azure"] = "local"
    log_level: str = "INFO"
    app_public_url: str = "http://localhost:3000"
    allowed_cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # --- database ---
    database_url: str = "postgresql+asyncpg://cowo:cowo@localhost:5432/cowo"
    db_pool_size: int = 10
    db_max_overflow: int = 10

    # --- auth ---
    dev_auth_bypass: bool = False
    clerk_enabled: bool = False
    clerk_jwks_url: str = ""
    clerk_issuer: str = ""

    # --- billing ---
    billing_adapter: Literal["mock_admin"] = "mock_admin"
    admin_api_secret: SecretStr = SecretStr("")
    seed_pool_micro_usd: int = 5_000_000
    seed_max_seats: int = 10
    seed_max_active_branches: int = 25
    max_workspaces_per_user: int = 5
    reservation_ttl_seconds: int = 600
    reaper_interval_seconds: int = 60

    # --- BYOK vault ---
    key_vault_master_key: SecretStr = SecretStr("")
    key_vault_key_version: int = 1
    # Retired keys kept for decryption only: "1:<base64>,2:<base64>"
    key_vault_previous_keys: SecretStr = SecretStr("")

    # --- LLM ---
    llm_provider: Literal["mock", "free_chain"] = "mock"
    gemini_api_key: SecretStr = SecretStr("")
    groq_api_key: SecretStr = SecretStr("")
    openrouter_api_key: SecretStr = SecretStr("")
    mock_token_delay_ms: int = 15
    # Pause before each mock agent step, long enough to pause, steer or hand off by hand.
    mock_step_delay_ms: int = 400
    llm_connect_timeout_seconds: float = 5.0
    llm_read_timeout_seconds: float = 60.0
    llm_max_retries: int = 2
    # Must stay below reservation_ttl_seconds, or the reaper could release a live reservation.
    stream_max_seconds: int = 480
    byok_max_output_tokens: int = 16_000
    # JSON list of extra/overriding model specs; see services/llm_router/catalog.py
    model_catalog_overrides: str = ""

    # --- context management ---
    context_budget_tokens: int = 100_000
    compaction_threshold: float = Field(default=0.65, gt=0, le=1)

    # --- free demo guardrails ---
    demo_free_mode: bool = True
    demo_daily_turn_cap: int = 40
    demo_user_rpm: int = 6
    platform_max_output_tokens: int = 1024
    # Merge checks return JSON, which is useless when cut off, so they get more room than a chat turn.
    analysis_max_output_tokens: int = 3000

    # --- observability ---
    sentry_dsn: SecretStr = SecretStr("")

    @property
    def cors_origins(self) -> list[str]:
        origins = [o.strip().rstrip("/") for o in self.allowed_cors_origins.split(",") if o.strip()]
        public = self.app_public_url.rstrip("/")
        return origins if public in origins else [*origins, public]

    @model_validator(mode="after")
    def _guard_unsafe_combinations(self) -> "Settings":
        if self.dev_auth_bypass and self.env != "local":
            raise ValueError("DEV_AUTH_BYPASS=true is only allowed when ENV=local")
        if self.dev_auth_bypass and self.clerk_enabled:
            raise ValueError("Enable either DEV_AUTH_BYPASS or CLERK_ENABLED, not both")
        if self.clerk_enabled and not (self.clerk_jwks_url and self.clerk_issuer):
            raise ValueError("CLERK_ENABLED=true requires CLERK_JWKS_URL and CLERK_ISSUER")
        if self.env != "local" and self.admin_api_secret.get_secret_value() in INSECURE_ADMIN_SECRETS:
            raise ValueError("Set a strong ADMIN_API_SECRET outside local development")
        if self.stream_max_seconds >= self.reservation_ttl_seconds:
            raise ValueError("STREAM_MAX_SECONDS must be lower than RESERVATION_TTL_SECONDS")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
