from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Infrastructure
    DATABASE_URL: str = "postgresql://postgres:password@localhost:5432/receipts_db"
    REDIS_URL: str = "redis://localhost:6379/0"

    # Gemini
    GEMINI_API_KEY: str = ""

    # File handling
    UPLOAD_DIR: str = "uploads"
    MAX_FILE_SIZE: int = 5 * 1024 * 1024  # 5 MB
    REPORT_DIR: str = "reports"
    MAX_EXPORT_ROWS: int = 50_000
    REPORT_RETENTION_HOURS: int = 24
    REPORT_CLEANUP_INTERVAL_SECONDS: int = 3600
    CSV_STREAM_DELAY_MS: int = 0
    MAX_REPORT_DISK_MB: int = 0
    REPORT_DOWNLOAD_TOKEN_TTL_SECONDS: int = 300
    REPORT_GENERATE_RATE_LIMIT_PER_MIN: int = 5
    REPORT_STATEMENT_TIMEOUT_MS: int = 45000

    # Celery worker pool size (maps to celery worker -c)
    MAX_CONCURRENCY: int = 4

    # Per-process AI call rate limit (requests per minute, enforced inside the Celery worker)
    RATE_LIMIT_PER_MIN: int = 10

    # Per-IP API rate limit (requests per minute, enforced at the FastAPI middleware level)
    IP_RATE_LIMIT_PER_MIN: int = 60

    # AI HTTP timeouts (seconds)
    AI_CONNECT_TIMEOUT: float = 5.0
    AI_READ_TIMEOUT: float = 30.0

    # Circuit breaker
    CIRCUIT_BREAKER_THRESHOLD: int = 5   # consecutive failures before opening
    CIRCUIT_BREAKER_COOLDOWN_SECS: int = 60  # seconds before trying again

    # JWT — set JWT_SECRET to a long random string in production
    JWT_SECRET: str = "change-me-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_HOURS: int = 24

    class Config:
        env_file = ".env"

    def validate_required(self) -> None:
        """Raise RuntimeError on startup if any critical env var is missing."""
        if not self.GEMINI_API_KEY:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured. "
                "Set it via the GEMINI_API_KEY environment variable or .env file."
            )


settings = Settings()
