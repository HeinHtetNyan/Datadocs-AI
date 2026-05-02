import logging
import sys
from contextvars import ContextVar

# Exposed so middleware can set it per request and the Celery worker
# can leave it at the default ("-") for non-HTTP log records.
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


class _RequestIDFilter(logging.Filter):
    """Stamp every log record with the current request_id context variable."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def configure_logging() -> None:
    """Configure the root logger once. Call from the API entry point and Celery worker init."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | req=%(request_id)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
        # force=True ensures we own the root handler even if a third-party
        # library called basicConfig first (Python 3.8+).
        force=True,
    )
    # Attach the filter to every root handler so request_id is always present.
    _filter = _RequestIDFilter()
    for handler in logging.root.handlers:
        handler.addFilter(_filter)

    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
