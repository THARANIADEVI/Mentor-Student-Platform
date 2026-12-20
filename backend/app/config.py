import logging

from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("mentor_platform")

INSECURE_JWT_SECRETS = {
    "",
    "change-me-before-deploy",
    "replace-with-a-long-random-secret",
    "secret",
    "changeme",
}


class Settings(BaseSettings):
    database_url: str = "sqlite:///./mentor_platform.db"
    jwt_secret: str = "change-me-before-deploy"
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 720
    cors_origins: str = "http://localhost:3000"
    environment: str = "development"

    # Code execution is a remote-code-execution feature by design. It is off
    # unless explicitly enabled, and even then it is not a security sandbox.
    code_execution_enabled: bool = False
    code_timeout_seconds: int = 5
    code_max_chars: int = 20000
    code_memory_limit_mb: int = 512
    # Optional unprivileged UID used when the API runs as root (POSIX only).
    code_run_uid: int | None = None

    # Simple in-process abuse protection. Disable when load testing.
    rate_limit_enabled: bool = True
    auth_rate_limit_per_minute: int = 20
    register_rate_limit_per_minute: int = 10
    code_run_rate_limit_per_minute: int = 20
    ws_messages_per_10s: int = 400

    max_request_bytes: int = 1_000_000
    db_pool_size: int = 20
    db_max_overflow: int = 40
    db_pool_timeout: int = 10

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()


def validate_settings() -> None:
    """Fail closed on insecure production configuration."""
    is_sqlite = settings.database_url.strip().lower().startswith("sqlite")
    secret = (settings.jwt_secret or "").strip()

    if secret in INSECURE_JWT_SECRETS or len(secret) < 32:
        message = (
            "JWT_SECRET is using an insecure or short value. Set a random "
            "secret of at least 32 characters before exposing the API."
        )
        if is_sqlite and settings.environment.lower() != "production":
            logger.warning(message)
        else:
            raise RuntimeError(message)

    if settings.jwt_algorithm not in {"HS256", "HS384", "HS512"}:
        raise RuntimeError("JWT_ALGORITHM must be an HMAC algorithm (HS256/384/512)")

    origins = [x.strip() for x in settings.cors_origins.split(",") if x.strip()]
    if "*" in origins and settings.environment.lower() == "production":
        raise RuntimeError("CORS_ORIGINS must list explicit origins in production")

    if settings.code_execution_enabled and not is_sqlite:
        logger.warning(
            "CODE_EXECUTION_ENABLED is on. Code runs with the API process "
            "privileges and is NOT sandboxed; use an isolated runner."
        )
