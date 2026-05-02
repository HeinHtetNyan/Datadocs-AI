"""
FastAPI/Starlette middleware for cross-cutting concerns.

RequestIDMiddleware   — propagates or generates X-Request-ID per request.
IPRateLimitMiddleware — sliding-window per-IP rate limiter (in-memory).
"""
import collections
import threading
import time
import uuid
from typing import Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.logging import request_id_var

# Request-ID propagation
class RequestIDMiddleware(BaseHTTPMiddleware):
    """
    Accept an X-Request-ID header from upstream (e.g. load balancer) for
    distributed tracing, or mint a new UUID4. The ID is stored in a
    ContextVar so every log record in the same async context carries it,
    and echoed back in the X-Request-ID response header.
    """

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        token = request_id_var.set(req_id)
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = req_id
        return response


# Per-IP sliding-window rate limiter
class _IPWindow:
    __slots__ = ("timestamps",)

    def __init__(self) -> None:
        self.timestamps: collections.deque[float] = collections.deque()


class IPRateLimitMiddleware(BaseHTTPMiddleware):
    """
    Rejects requests from a single IP that exceed `limit_per_min` within any
    rolling 60-second window. The in-memory table is capped at MAX_TRACKED_IPS
    entries; when full, one arbitrary entry is evicted to stay bounded.

    Uses X-Forwarded-For (first hop) when present, falling back to the direct
    client address — consistent with how nginx forwards real IPs.
    """

    _MAX_TRACKED_IPS = 10_000

    def __init__(self, app, limit_per_min: int) -> None:
        super().__init__(app)
        self._limit = limit_per_min
        self._windows: dict[str, _IPWindow] = {}
        self._lock = threading.Lock()

    def _client_ip(self, request: Request) -> str:
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        ip = self._client_ip(request)
        now = time.monotonic()
        cutoff = now - 60.0

        with self._lock:
            window = self._windows.get(ip)
            if window is None:
                if len(self._windows) >= self._MAX_TRACKED_IPS:
                    self._windows.pop(next(iter(self._windows)))
                window = _IPWindow()
                self._windows[ip] = window

            while window.timestamps and window.timestamps[0] < cutoff:
                window.timestamps.popleft()

            if len(window.timestamps) >= self._limit:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests. Please slow down."},
                    headers={"Retry-After": "60"},
                )

            window.timestamps.append(now)

        return await call_next(request)
