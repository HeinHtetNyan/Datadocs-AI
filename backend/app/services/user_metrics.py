"""
Lightweight user lifecycle metrics stored in Redis.
"""
import logging

import redis as redis_lib

from app.core.config import settings

logger = logging.getLogger(__name__)
_USERS_DELETED_KEY = "metrics:users_deleted_count"


def _redis():
    return redis_lib.from_url(
        settings.REDIS_URL,
        socket_connect_timeout=2,
        decode_responses=True,
    )


def increment_users_deleted_count() -> None:
    try:
        _redis().incr(_USERS_DELETED_KEY)
    except Exception as exc:
        logger.warning("user_metrics.increment_deleted_failed | error=%s", exc)


def fetch_users_deleted_count() -> int:
    try:
        raw = _redis().get(_USERS_DELETED_KEY)
        return int(raw or 0)
    except Exception as exc:
        logger.warning("user_metrics.fetch_deleted_failed | error=%s", exc)
        return 0
