"""Shared HTTP 429 rate-limit retry helpers (`Retry-After`, bounded backoff & jitter)."""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable
from datetime import UTC
from email.utils import parsedate_to_datetime

MAX_RATE_LIMIT_RETRIES = 3
DEFAULT_RATE_LIMIT_BASE_DELAY = 3.0  # Tuned for the ~20 req/min Gemini Notebook API quota
MAX_RATE_LIMIT_DELAY_SECONDS = 60.0
MAX_PAGINATION_PAGES = 1000


def parse_retry_after_seconds(
    header_value: str | None,
    *,
    now: float | None = None,
) -> float | None:
    """Parse an HTTP `Retry-After` header (delta seconds or HTTP-date) into seconds."""
    if not header_value:
        return None
    cleaned = header_value.strip()
    if not cleaned:
        return None

    try:
        numeric = float(cleaned)
        if not math.isfinite(numeric):
            return None
        return max(0.0, numeric)
    except ValueError:
        pass

    try:
        parsed_dt = parsedate_to_datetime(cleaned)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        now_ts = time.time() if now is None else now
        return max(0.0, parsed_dt.timestamp() - now_ts)
    except (TypeError, ValueError, OverflowError):
        return None


def compute_rate_limit_delay(
    retry_after_header: str | None,
    attempt: int,
    *,
    base_delay: float = DEFAULT_RATE_LIMIT_BASE_DELAY,
    max_delay: float = MAX_RATE_LIMIT_DELAY_SECONDS,
    jitter_fn: Callable[[float, float], float] | None = None,
    now: float | None = None,
) -> float:
    """Compute a bounded retry delay honoring `Retry-After` with small jitter."""
    rng = jitter_fn or random.uniform
    parsed = parse_retry_after_seconds(retry_after_header, now=now)
    if parsed is not None:
        clamped = min(max_delay, max(0.0, parsed))
        jitter_cap = min(1.0, max(0.05, clamped * 0.1)) if clamped < max_delay else 0.0
        jitter = rng(0.0, jitter_cap) if jitter_cap > 0 else 0.0
        return min(max_delay, clamped + jitter)

    exp_delay = min(max_delay, base_delay * (2 ** max(0, attempt)))
    jitter_cap = min(1.5, exp_delay * 0.25) if exp_delay < max_delay else 0.0
    jitter = rng(0.0, jitter_cap) if jitter_cap > 0 else 0.0
    return min(max_delay, exp_delay + jitter)
