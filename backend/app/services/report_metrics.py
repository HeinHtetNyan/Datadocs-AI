"""
Lightweight report-export metrics stored in Redis.
"""
import logging

import redis as redis_lib

from app.core.config import settings

logger = logging.getLogger(__name__)

_KEYS = {
    "counts": "metrics:reports:counts",
    "totals": "metrics:reports:totals",
}


def _redis():
    return redis_lib.from_url(
        settings.REDIS_URL,
        socket_connect_timeout=2,
        decode_responses=True,
    )


def record_report_generated(duration_seconds: float, rows: int) -> None:
    try:
        r = _redis()
        pipe = r.pipeline()
        pipe.incr(f'{_KEYS["counts"]}:generated')
        pipe.hincrbyfloat(_KEYS["totals"], "total_generation_time", float(duration_seconds))
        pipe.hincrby(_KEYS["totals"], "total_rows", int(rows))
        pipe.execute()
    except Exception as exc:
        logger.warning("report_metrics.record_generated_failed | error=%s", exc)


def record_report_failed() -> None:
    try:
        _redis().incr(f'{_KEYS["counts"]}:failed')
    except Exception as exc:
        logger.warning("report_metrics.record_failed_failed | error=%s", exc)


def fetch_report_metrics() -> dict:
    data = {
        "reports_generated_count": 0,
        "reports_failed_count": 0,
        "avg_generation_time": None,
        "avg_rows_per_report": None,
    }
    try:
        r = _redis()
        generated_raw, failed_raw = r.mget(
            f'{_KEYS["counts"]}:generated',
            f'{_KEYS["counts"]}:failed',
        )
        totals = r.hgetall(_KEYS["totals"])
        generated = int(generated_raw or 0)
        failed = int(failed_raw or 0)
        total_generation_time = float(totals.get("total_generation_time", 0.0) or 0.0)
        total_rows = int(totals.get("total_rows", 0) or 0)

        data["reports_generated_count"] = generated
        data["reports_failed_count"] = failed
        if generated > 0:
            data["avg_generation_time"] = round(total_generation_time / generated, 3)
            data["avg_rows_per_report"] = round(total_rows / generated, 2)
    except Exception as exc:
        logger.warning("report_metrics.fetch_failed | error=%s", exc)
    return data
