"""Bounded exponential backoff with jitter for retryable AI provider errors."""

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

from pkm.domain.exceptions import AIRateLimitError, AITransientError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Parameters governing bounded retry delays for transient/rate-limit failures."""

    max_retries: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0
    jitter_ratio: float = 0.25


def execute_with_retry[T](
    fn: Callable[[], T],
    *,
    policy: RetryPolicy,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[], float] = random.random,
) -> T:
    """Execute `fn`, retrying only retryable AI rate-limit and transient failures."""
    attempt = 0
    while True:
        try:
            return fn()
        except (AIRateLimitError, AITransientError) as exc:
            if attempt >= policy.max_retries:
                raise

            base_delay = min(
                policy.max_delay_seconds,
                policy.base_delay_seconds * (2**attempt),
            )
            if (
                isinstance(exc, AIRateLimitError)
                and exc.retry_after_seconds is not None
                and exc.retry_after_seconds > 0
            ):
                base_delay = min(
                    policy.max_delay_seconds,
                    max(base_delay, exc.retry_after_seconds),
                )

            jitter_span = base_delay * policy.jitter_ratio
            jittered = max(0.0, base_delay + ((rand() * 2.0 - 1.0) * jitter_span))

            logger.warning(
                "Retryable AI error (%s/%s) on attempt %d/%d; retrying in %.2fs",
                exc.provider or "unknown",
                exc.error_code or type(exc).__name__,
                attempt + 1,
                policy.max_retries,
                jittered,
            )
            sleep(jittered)
            attempt += 1
