import base64
import json
import logging
import re
import threading
import time

import requests

from app.core.config import settings

logger = logging.getLogger(__name__)

GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-2.5-flash:generateContent"
)

RECEIPT_PROMPT = (
    "Extract receipt data and return ONLY valid JSON with no extra text, "
    "no markdown, no explanation. Required fields: "
    "merchant (string), date (string), total (number), items (array of {name, price})."
)

_FENCE_RE = re.compile(r"```(?:json)?(.*?)```", re.DOTALL)


class AIExtractionError(Exception):
    """Raised when the Gemini response cannot be parsed or fails validation."""


# Rate limiter — sliding-window, per worker process
class _RateLimiter:
    """Sliding-window rate limiter. Blocks the calling thread when the limit is reached."""

    def __init__(self, max_per_min: int) -> None:
        self._max = max_per_min
        self._calls: list[float] = []
        self._lock = threading.Lock()

    def wait_if_needed(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._calls = [t for t in self._calls if t > now - 60.0]
                if len(self._calls) < self._max:
                    self._calls.append(now)
                    return
                wait_secs = 60.0 - (now - self._calls[0])

            logger.warning("ai.throttled | wait_s=%.1f limit_per_min=%d", wait_secs, self._max)
            time.sleep(max(wait_secs, 0.5))


# Circuit breaker — in-memory, per worker process
class _CircuitBreaker:
    """
    Three-state circuit breaker: CLOSED → OPEN → HALF_OPEN → CLOSED.

    CLOSED  : normal operation; failures accumulate.
    OPEN    : all calls fail fast for `cooldown` seconds.
    HALF_OPEN: one probe call allowed; success → CLOSED, failure → OPEN again.
    """

    _CLOSED = "CLOSED"
    _OPEN = "OPEN"
    _HALF_OPEN = "HALF_OPEN"

    def __init__(self, threshold: int, cooldown: int) -> None:
        self._threshold = threshold
        self._cooldown = cooldown
        self._failures = 0
        self._state = self._CLOSED
        self._opened_at: float = 0.0
        self._lock = threading.Lock()

    def before_call(self) -> None:
        """Raise AIExtractionError immediately if the circuit is open."""
        with self._lock:
            if self._state == self._OPEN:
                elapsed = time.monotonic() - self._opened_at
                if elapsed >= self._cooldown:
                    self._state = self._HALF_OPEN
                    logger.info(
                        "ai.circuit_half_open | elapsed_s=%.0f", elapsed
                    )
                else:
                    remaining = self._cooldown - elapsed
                    logger.error(
                        "ai.circuit_open | remaining_s=%.0f threshold=%d",
                        remaining, self._threshold,
                    )
                    raise AIExtractionError(
                        f"Circuit breaker open — cooling down for {remaining:.0f}s more."
                    )

    def on_success(self) -> None:
        with self._lock:
            if self._state == self._HALF_OPEN:
                self._state = self._CLOSED
                self._failures = 0
                logger.info("ai.circuit_closed")
            elif self._state == self._CLOSED:
                self._failures = 0

    def on_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state in (self._HALF_OPEN, self._CLOSED) and (
                self._failures >= self._threshold or self._state == self._HALF_OPEN
            ):
                self._state = self._OPEN
                self._opened_at = time.monotonic()
                logger.error(
                    "ai.circuit_open | failures=%d threshold=%d",
                    self._failures, self._threshold,
                )


# Module-level singletons — one per worker process (Celery uses forked processes).
_rate_limiter = _RateLimiter(max_per_min=settings.RATE_LIMIT_PER_MIN)
_circuit_breaker = _CircuitBreaker(
    threshold=settings.CIRCUIT_BREAKER_THRESHOLD,
    cooldown=settings.CIRCUIT_BREAKER_COOLDOWN_SECS,
)


# Public API
def extract_receipt_data(file_path: str, mime_type: str) -> dict:
    """Read image, call Gemini through the rate limiter and circuit breaker."""
    logger.info("ai.request | file=%s mime=%s", file_path, mime_type)

    _circuit_breaker.before_call()
    _rate_limiter.wait_if_needed()

    image_b64 = _read_image_b64(file_path)
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": RECEIPT_PROMPT},
                    {"inline_data": {"mime_type": mime_type, "data": image_b64}},
                ]
            }
        ]
    }

    try:
        response = requests.post(
            f"{GEMINI_URL}?key={settings.GEMINI_API_KEY}",
            json=payload,
            timeout=(settings.AI_CONNECT_TIMEOUT, settings.AI_READ_TIMEOUT),
        )

        if response.status_code == 429:
            logger.warning(
                "ai.rate_limited_retry | status=429 url=%s", response.url.split("?")[0]
            )
            _circuit_breaker.on_failure()
            response.raise_for_status()  # let Celery retry handle it

        if response.status_code == 408 or "timeout" in response.text.lower():
            logger.warning("ai.timeout | status=%d", response.status_code)
            _circuit_breaker.on_failure()
            response.raise_for_status()

        response.raise_for_status()

    except requests.exceptions.Timeout as exc:
        logger.warning("ai.timeout | error=%s", exc)
        _circuit_breaker.on_failure()
        raise AIExtractionError(f"Gemini request timed out: {exc}") from exc

    except requests.exceptions.HTTPError:
        _circuit_breaker.on_failure()
        raise

    try:
        raw_text: str = response.json()["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError) as exc:
        _circuit_breaker.on_failure()
        raise AIExtractionError(f"Unexpected Gemini response shape: {exc}") from exc

    logger.info(
        "ai.response | chars=%d snippet=%.120r", len(raw_text), raw_text,
    )

    data = _parse_with_fallback(raw_text)
    _validate_fields(data)

    _circuit_breaker.on_success()
    logger.info(
        "ai.parse_success | merchant=%s total=%s", data.get("merchant"), data.get("total")
    )
    return data


def build_field_metadata(data: dict) -> dict:
    """
    Build initial per-field metadata for an AI-extracted result.

    Each field is stamped with source="ai", corrected=False, and confidence=None
    (Gemini does not return per-field confidence scores).
    """
    return {
        field: {"source": "ai", "confidence": None, "corrected": False}
        for field in data
    }


# Internal helpers
def _read_image_b64(file_path: str) -> str:
    try:
        with open(file_path, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")
    except OSError as exc:
        raise AIExtractionError(f"Cannot read file '{file_path}': {exc}") from exc


def _parse_with_fallback(raw: str) -> dict:
    """
    Two-pass JSON extraction:
      Pass 1 — strip markdown fences, try json.loads.
      Pass 2 — extract the first balanced JSON object, retry once.
    """
    cleaned = _strip_fences(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        logger.warning("ai.parse_pass1_failed | attempting extraction from raw text")

    extracted = _extract_json_object(raw)
    if extracted is None:
        logger.error("ai.parse_failed | no JSON object found in response")
        raise AIExtractionError("Gemini response contains no parseable JSON object.")

    try:
        result = json.loads(extracted)
        logger.info("ai.parse_pass2_success")
        return result
    except json.JSONDecodeError as exc:
        logger.error("ai.parse_failed | extracted text still invalid: %s", exc)
        raise AIExtractionError(f"Cannot parse JSON after extraction: {exc}") from exc


def _strip_fences(text: str) -> str:
    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip()
    return text.strip()


def _extract_json_object(text: str) -> str | None:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start : end + 1]


def _validate_fields(data: dict) -> None:
    merchant = data.get("merchant")
    if not isinstance(merchant, str) or not merchant.strip():
        logger.error("ai.validation_failed | field=merchant value=%r", merchant)
        raise AIExtractionError(
            "Required field 'merchant' is missing or not a non-empty string."
        )

    total = data.get("total")
    if not isinstance(total, (int, float)) or isinstance(total, bool):
        logger.error("ai.validation_failed | field=total value=%r", total)
        raise AIExtractionError(
            "Required field 'total' is missing or not a number."
        )
