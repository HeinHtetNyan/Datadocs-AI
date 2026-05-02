from celery import Celery
from celery.signals import worker_process_init

from app.core.config import settings


@worker_process_init.connect
def _configure_worker_logging(**kwargs):
    """Apply shared logging config in each forked worker process."""
    from app.core.logging import configure_logging
    configure_logging()

celery_app = Celery(
    "receipt_processor",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    # Explicit include avoids auto-discovery across the whole package.
    include=["app.worker.processor", "app.worker.report_tasks"],
)

celery_app.conf.update(
    # Serialisation
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # Acknowledge the message only after the task finishes, so a worker
    # crash mid-task causes Redis to re-deliver it to another worker.
    task_acks_late=True,
    # Expose STARTED state so the DB status and Celery state stay in sync.
    task_track_started=True,
    # One task at a time per worker process — our tasks do network I/O so
    # the bottleneck is the Gemini API, not the CPU.
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    # Default pool size; overridden by `celery worker -c N` at the CLI.
    worker_concurrency=settings.MAX_CONCURRENCY,
)
