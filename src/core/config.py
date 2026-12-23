"""Application configuration settings."""
from pathlib import Path
from typing import List

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "Agent Flight Recorder"
    ENVIRONMENT: str = "development"
    DEBUG: bool = True

    # API & CORS
    API_V1_PREFIX: str = "/api/v1"
    CORS_ORIGINS: List[str] = ["http://localhost:3000", "http://localhost:8000"]

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://app_user:app_password@localhost:5432/baseline"
    DATABASE_DSN_FILE: str = ""

    # Security
    JWT_SECRET: str = "insecure-dev-secret-change-in-production-00000000"
    JWT_ALGORITHM: str = "HS256"
    CURSOR_HMAC_SECRET: str = ""
    OIDC_ISSUER: str = ""
    OIDC_CLIENT_ID: str = ""
    OIDC_JWKS_URI: str = ""
    OIDC_HTTP_TIMEOUT_SECONDS: float = 5.0

    # Storage
    ARTIFACT_STORAGE_PATH: str = "/tmp/artifacts"

    # Per-project quotas and request rate limit (0 disables a limit)
    EVENT_DAILY_QUOTA: int = 100000
    REPLAY_DAILY_QUOTA: int = 1000
    PROJECT_DAILY_ARTIFACT_BYTES_QUOTA: int = 2 * 1024 * 1024 * 1024
    RATE_LIMIT_REQUESTS_PER_MINUTE: int = 600

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True, extra="ignore")

    @model_validator(mode="after")
    def _load_database_dsn(self):
        """Load the database DSN from a mounted secret file when configured."""
        dsn = self.DATABASE_URL
        if self.DATABASE_DSN_FILE:
            path = Path(self.DATABASE_DSN_FILE)
            try:
                dsn = path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ValueError(f"cannot read DATABASE_DSN_FILE: {path}") from exc
            if not dsn:
                raise ValueError("DATABASE_DSN_FILE is empty")
        if dsn.startswith("postgresql://"):
            dsn = "postgresql+asyncpg://" + dsn[len("postgresql://"):]
        elif dsn.startswith("postgres://"):
            dsn = "postgresql+asyncpg://" + dsn[len("postgres://"):]
        self.DATABASE_URL = dsn
        return self


settings = Settings()
