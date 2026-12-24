"""Proactive per-minute token pacing and daily token budget enforcement."""

import time
from collections import deque
from collections.abc import Callable
from datetime import date

from pkm.domain.exceptions import AIDailyBudgetExceededError
from pkm.utils.dates import utc_now


class TokenBudgetLimiter:
    """Sliding-window TPM pacer and UTC daily token budget guard for one provider."""

    def __init__(
        self,
        *,
        provider_name: str,
        tokens_per_minute: int,
        daily_token_budget: int,
        initial_daily_tokens: int = 0,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        date_provider: Callable[[], date] | None = None,
    ) -> None:
        self._provider_name = provider_name
        self._tokens_per_minute = max(tokens_per_minute, 0)
        self._daily_token_budget = max(daily_token_budget, 0)
        self._window_seconds = window_seconds
        self._clock = clock
        self._sleep = sleep
        self._date_provider = date_provider or (lambda: utc_now().date())

        self._current_day: date = self._date_provider()
        self._daily_used: int = max(initial_daily_tokens, 0)
        self._window: deque[tuple[float, int]] = deque()
        self._window_used: int = 0

    @property
    def daily_tokens_used(self) -> int:
        """Total tokens consumed or reserved for the current UTC day."""
        self._reset_if_new_day()
        return self._daily_used

    @property
    def remaining_daily_tokens(self) -> int | None:
        """Remaining daily tokens, or None when daily budget enforcement is disabled (0)."""
        self._reset_if_new_day()
        if self._daily_token_budget == 0:
            return None
        return max(0, self._daily_token_budget - self._daily_used)

    def _reset_if_new_day(self) -> None:
        today = self._date_provider()
        if today != self._current_day:
            self._current_day = today
            self._daily_used = 0

    def _evict_expired(self, now: float) -> None:
        cutoff = now - self._window_seconds
        while self._window and self._window[0][0] <= cutoff:
            _, expired_tokens = self._window.popleft()
            self._window_used = max(0, self._window_used - expired_tokens)

    def acquire(self, estimated_tokens: int) -> int:
        """Enforce daily cap, proactively pace TPM, and reserve `estimated_tokens`."""
        self._reset_if_new_day()
        reserved = max(estimated_tokens, 0)

        if (
            self._daily_token_budget > 0
            and self._daily_used + reserved > self._daily_token_budget
        ):
            raise AIDailyBudgetExceededError(
                f"Daily token budget exhausted for {self._provider_name} "
                f"({self._daily_used}/{self._daily_token_budget} used, need {reserved}).",
                provider=self._provider_name,
                error_code="daily_budget_exceeded",
            )

        now = self._clock()
        if self._tokens_per_minute > 0 and reserved > 0:
            # Cap single-request window check so one oversized valid request cannot deadlock.
            effective_need = min(reserved, self._tokens_per_minute)
            while True:
                self._evict_expired(now)
                if self._window_used + effective_need <= self._tokens_per_minute:
                    break
                if not self._window:
                    break
                oldest_ts = self._window[0][0]
                wait_seconds = max(0.001, (oldest_ts + self._window_seconds) - now)
                self._sleep(wait_seconds)
                now = self._clock()

        if reserved > 0:
            self._window.append((now, reserved))
            self._window_used += reserved
            self._daily_used += reserved
        return reserved

    def reconcile(self, reserved_tokens: int, actual_tokens: int) -> None:
        """Adjust reserved daily and sliding-window counts to match actual provider usage."""
        self._reset_if_new_day()
        actual = max(actual_tokens, 0)
        delta = actual - max(reserved_tokens, 0)
        self._daily_used = max(0, self._daily_used + delta)

        if self._window and self._window[-1][1] == reserved_tokens:
            ts, _ = self._window.pop()
            self._window_used = max(0, self._window_used - reserved_tokens)
            if actual > 0:
                self._window.append((ts, actual))
                self._window_used += actual

    def release(self, reserved_tokens: int) -> None:
        """Refund a reservation when an upstream call failed before consuming tokens."""
        self.reconcile(reserved_tokens, 0)
