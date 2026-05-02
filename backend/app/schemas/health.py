from typing import Optional
from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str    # "ok" | "degraded"
    database: str  # "reachable" | "unreachable"


class ReadyResponse(BaseModel):
    ready: bool
    database: str  # "ok" | "error: <detail>"
    redis: str     # "ok" | "error: <detail>"


class MetricsResponse(BaseModel):
    # Document counts by status
    total_documents: int
    processing_count: int
    success_count: int
    verified_count: int
    failed_count: int

    # AI processing latency (seconds), DONE documents only
    avg_processing_time_s: Optional[float] = None

    # How many documents hit each retry level {0: N, 1: N, 2: N}
    retry_distribution: dict[int, int] = {}

    # Approximate tasks waiting in the Celery queue (from Redis)
    queue_depth: Optional[int] = None

    # Report export metrics
    reports_generated_count: int = 0
    reports_failed_count: int = 0
    avg_generation_time: Optional[float] = None
    avg_rows_per_report: Optional[float] = None
    users_deleted_count: int = 0
