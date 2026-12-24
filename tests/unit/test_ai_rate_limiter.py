"""Unit tests for proactive TPM rate pacing, daily budgets, and retry policies."""

from datetime import date

import pytest

from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy, execute_with_retry
from pkm.domain.exceptions import (
    AIAuthError,
    AIDailyBudgetExceededError,
    AIRateLimitError,
    AIStructuredOutputError,
    AITransientError,
)


def test_rate_limiter_paces_sliding_window_and_reconciles_usage() -> None:
    """TPM limiter sleeps only until expired tokens free enough capacity."""
    now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = TokenBudgetLimiter(
        provider_name="groq",
        tokens_per_minute=1_000,
        daily_token_budget=10_000,
        window_seconds=60.0,
        clock=fake_clock,
        sleep=fake_sleep,
    )

    r1 = limiter.acquire(700)
    assert r1 == 700
    assert sleeps == []

    # Second request needs 500 > remaining 300 in window -> sleeps 60s until r1 expires.
    r2 = limiter.acquire(500)
    assert r2 == 500
    assert sleeps == [pytest.approx(60.0)]

    # Reconcile r2 down from 500 estimated to 200 actual.
    limiter.reconcile(500, 200)
    assert limiter.daily_tokens_used == 900
    assert limiter.remaining_daily_tokens == 9_100


def test_rate_limiter_enforces_daily_budget_and_rolls_over_utc_day() -> None:
    """Exceeding daily token budget raises immediately and resets cleanly on a new UTC day."""
    current_day = [date(2026, 12, 21)]
    limiter = TokenBudgetLimiter(
        provider_name="groq",
        tokens_per_minute=0,
        daily_token_budget=1_000,
        initial_daily_tokens=800,
        date_provider=lambda: current_day[0],
    )

    with pytest.raises(AIDailyBudgetExceededError):
        limiter.acquire(300)

    # Next UTC day resets budget to 0.
    current_day[0] = date(2026, 12, 22)
    assert limiter.daily_tokens_used == 0
    assert limiter.acquire(300) == 300
    assert limiter.daily_tokens_used == 300


def test_execute_with_retry_honors_retry_after_and_fails_fast_on_non_retryable() -> None:
    """Retry wrapper backs off on 429/transient errors and never retries auth/budget errors."""
    sleeps: list[float] = []
    attempts = [0]

    def flaky_call() -> str:
        attempts[0] += 1
        if attempts[0] == 1:
            raise AIRateLimitError("slow down", provider="groq", retry_after_seconds=4.5)
        if attempts[0] == 2:
            raise AITransientError("503 unavailable", provider="groq", status_code=503)
        return "ok"

    result = execute_with_retry(
        flaky_call,
        policy=RetryPolicy(max_retries=3, base_delay_seconds=1.0, jitter_ratio=0.0),
        sleep=sleeps.append,
        rand=lambda: 0.5,
    )
    assert result == "ok"
    assert attempts[0] == 3
    assert sleeps == [4.5, 2.0]

    # Non-retryable errors must raise on attempt 1 without sleeping.
    for non_retryable in (
        AIAuthError("bad key", provider="groq", status_code=401),
        AIDailyBudgetExceededError("cap hit", provider="groq"),
        AIStructuredOutputError("bad json", provider="groq"),
    ):
        call_count = [0]
        no_sleeps: list[float] = []

        def fail_now(err: Exception = non_retryable, counter: list[int] = call_count) -> str:
            counter[0] += 1
            raise err

        with pytest.raises(type(non_retryable)):
            execute_with_retry(
                fail_now,
                policy=RetryPolicy(max_retries=3, base_delay_seconds=1.0),
                sleep=no_sleeps.append,
            )
        assert call_count[0] == 1
        assert no_sleeps == []
