"""High-level AI service with proactive pacing, retries, usage logging, and failover."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Self

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from pkm.ai.interfaces import AIProvider, AIResponseMeta, AITokenUsage
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy, execute_with_retry
from pkm.ai.schemas import (
    StructuredAIResult,
    TextAIResult,
    get_compact_json_schema,
    validate_structured_payload,
)
from pkm.database.repositories.operations import AIUsageRepository
from pkm.domain.exceptions import (
    AIAuthError,
    AIDailyBudgetExceededError,
    AIProviderError,
    AIRateLimitError,
    AITransientError,
)
from pkm.utils.tokens import estimate_tokens

logger = logging.getLogger(__name__)

_DEFAULT_EXPECTED_OUTPUT_TOKENS = 1_024


@dataclass(slots=True)
class AIProviderEndpoint:
    """Bundled provider client, model ID, token limiter, and retry policy."""

    provider: AIProvider
    model: str
    limiter: TokenBudgetLimiter
    retry_policy: RetryPolicy


class AIService:
    """Coordinate primary and fallback AI endpoints with seamless mid-run failover."""

    def __init__(
        self,
        *,
        primary: AIProviderEndpoint,
        fallback: AIProviderEndpoint | None = None,
        cooldown_seconds: float = 60.0,
        session_factory: sessionmaker[Session] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._cooldown_seconds = max(cooldown_seconds, 0.0)
        self._session_factory = session_factory
        self._clock = clock
        self._sleep = sleep

        self._primary_disabled_for_run = False
        self._primary_cooldown_until = 0.0
        self._last_failover_reason: str | None = None

    @property
    def primary_active(self) -> bool:
        """Return True when the primary endpoint is currently eligible for requests."""
        if self._primary_disabled_for_run:
            return False
        return self._clock() >= self._primary_cooldown_until

    @property
    def using_fallback(self) -> bool:
        """Return True when fallback is configured and primary is disabled or cooling down."""
        return self._fallback is not None and not self.primary_active

    def close(self) -> None:
        """Close underlying HTTP connections for primary and fallback providers."""
        self._primary.provider.close()
        if self._fallback is not None:
            self._fallback.provider.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _estimate_request_tokens(
        self, system_prompt: str, user_prompt: str, max_output_tokens: int | None
    ) -> int:
        input_est = estimate_tokens(system_prompt) + estimate_tokens(user_prompt) + 32
        output_est = (
            max_output_tokens if max_output_tokens is not None else _DEFAULT_EXPECTED_OUTPUT_TOKENS
        )
        return input_est + output_est

    def _record_usage(
        self,
        *,
        endpoint: AIProviderEndpoint,
        operation: str,
        usage: AITokenUsage,
        request_status: str,
        error_code: str | None = None,
        job_id: str | None = None,
    ) -> None:
        if self._session_factory is None:
            return
        with self._session_factory() as session, session.begin():
            AIUsageRepository(session).record(
                provider=endpoint.provider.provider_name,
                model=endpoint.model,
                operation=operation,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                request_status=request_status,
                error_code=error_code,
                job_id=job_id,
            )

    def _mark_primary_failed(self, exc: AIProviderError) -> str:
        code = exc.error_code or type(exc).__name__
        reason = f"{self._primary.provider.provider_name}:{code}"
        self._last_failover_reason = reason

        if isinstance(exc, (AIDailyBudgetExceededError, AIAuthError)):
            self._primary_disabled_for_run = True
            logger.warning(
                "Primary AI provider %s disabled for remainder of run (%s); "
                "continuing on fallback.",
                self._primary.provider.provider_name,
                code,
            )
        elif isinstance(exc, (AIRateLimitError, AITransientError)):
            retry_after = exc.retry_after_seconds if isinstance(exc, AIRateLimitError) else None
            cooldown = max(self._cooldown_seconds, retry_after or 0.0)
            self._primary_cooldown_until = self._clock() + cooldown
            logger.warning(
                "Primary AI provider %s cooling down for %.1fs after %s; continuing on fallback.",
                self._primary.provider.provider_name,
                cooldown,
                code,
            )
        else:
            logger.warning(
                "Primary AI provider %s failed with %s; falling back for this request.",
                self._primary.provider.provider_name,
                code,
            )
        return reason

    def _invoke_endpoint[ResultT](
        self,
        *,
        endpoint: AIProviderEndpoint,
        operation: str,
        estimated_tokens: int,
        call_fn: Callable[[AIProviderEndpoint], ResultT],
        used_fallback: bool,
        fallback_reason: str | None,
        job_id: str | None,
    ) -> tuple[ResultT, AIResponseMeta]:
        started = self._clock()
        reserved: int | None = None
        try:
            reserved = endpoint.limiter.acquire(estimated_tokens)
            result = execute_with_retry(
                lambda: call_fn(endpoint),
                policy=endpoint.retry_policy,
                sleep=self._sleep,
            )
        except AIProviderError as exc:
            reported_usage = endpoint.provider.last_usage
            if reserved is not None:
                if reported_usage is not None and reported_usage.total_tokens > 0:
                    endpoint.limiter.reconcile(reserved, reported_usage.total_tokens)
                else:
                    endpoint.limiter.release(reserved)

            self._record_usage(
                endpoint=endpoint,
                operation=operation,
                usage=reported_usage or AITokenUsage(),
                request_status="failed",
                error_code=exc.error_code or type(exc).__name__,
                job_id=job_id,
            )
            raise

        usage = endpoint.provider.last_usage or AITokenUsage(
            input_tokens=estimated_tokens, output_tokens=0
        )
        if reserved is not None:
            endpoint.limiter.reconcile(reserved, usage.total_tokens)

        self._record_usage(
            endpoint=endpoint,
            operation=operation,
            usage=usage,
            request_status="succeeded",
            job_id=job_id,
        )
        latency_ms = max(0, int((self._clock() - started) * 1000))
        meta = AIResponseMeta(
            provider=endpoint.provider.provider_name,
            model=endpoint.model,
            usage=usage,
            latency_ms=latency_ms,
            used_fallback=used_fallback,
            fallback_reason=fallback_reason,
        )
        return result, meta

    def _run_with_failover[ResultT](
        self,
        *,
        operation: str,
        estimated_tokens: int,
        call_fn: Callable[[AIProviderEndpoint], ResultT],
        job_id: str | None,
    ) -> tuple[ResultT, AIResponseMeta]:
        primary_error: AIProviderError | None = None
        fallback_reason = self._last_failover_reason

        if self.primary_active or self._fallback is None:
            try:
                return self._invoke_endpoint(
                    endpoint=self._primary,
                    operation=operation,
                    estimated_tokens=estimated_tokens,
                    call_fn=call_fn,
                    used_fallback=False,
                    fallback_reason=None,
                    job_id=job_id,
                )
            except AIProviderError as exc:
                if self._fallback is None:
                    raise
                primary_error = exc
                fallback_reason = self._mark_primary_failed(exc)

        assert self._fallback is not None
        try:
            return self._invoke_endpoint(
                endpoint=self._fallback,
                operation=operation,
                estimated_tokens=estimated_tokens,
                call_fn=call_fn,
                used_fallback=True,
                fallback_reason=fallback_reason,
                job_id=job_id,
            )
        except AIProviderError as fallback_exc:
            if primary_error is not None:
                raise fallback_exc from primary_error
            raise

    def generate_structured[ModelT: BaseModel](
        self,
        *,
        operation: str,
        system_prompt: str,
        user_prompt: str,
        schema_model: type[ModelT],
        temperature: float | None = 0.0,
        max_output_tokens: int | None = None,
        job_id: str | None = None,
    ) -> StructuredAIResult[ModelT]:
        """Generate and validate a Pydantic-typed structured response with failover."""
        response_schema = get_compact_json_schema(schema_model)
        estimated = self._estimate_request_tokens(system_prompt, user_prompt, max_output_tokens)

        def _call(endpoint: AIProviderEndpoint) -> ModelT:
            raw_dict = endpoint.provider.generate_structured(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                response_schema=response_schema,
                model=endpoint.model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )
            return validate_structured_payload(
                raw_dict,
                schema_model,
                provider=endpoint.provider.provider_name,
                model=endpoint.model,
            )

        data, meta = self._run_with_failover(
            operation=operation,
            estimated_tokens=estimated,
            call_fn=_call,
            job_id=job_id,
        )
        return StructuredAIResult(data=data, meta=meta)

    def generate_text(
        self,
        *,
        operation: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        job_id: str | None = None,
    ) -> TextAIResult:
        """Generate plain text output with pacing, retries, and automatic failover."""
        estimated = self._estimate_request_tokens(system_prompt, user_prompt, max_output_tokens)

        def _call(endpoint: AIProviderEndpoint) -> str:
            return endpoint.provider.generate_text(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=endpoint.model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )

        text, meta = self._run_with_failover(
            operation=operation,
            estimated_tokens=estimated,
            call_fn=_call,
            job_id=job_id,
        )
        return TextAIResult(text=text, meta=meta)
