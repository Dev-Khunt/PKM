"""Factory helpers constructing configured primary and fallback AI endpoints."""

import logging

from sqlalchemy.orm import Session, sessionmaker

from pkm.ai.interfaces import AIProvider
from pkm.ai.providers.groq_provider import GroqProvider
from pkm.ai.providers.openrouter_provider import OpenRouterProvider
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.config.settings import Settings
from pkm.database.repositories.operations import AIUsageRepository

logger = logging.getLogger(__name__)


def _seed_daily_tokens(
    session_factory: sessionmaker[Session] | None, *, provider_name: str
) -> int:
    if session_factory is None:
        return 0
    with session_factory() as session:
        return AIUsageRepository(session).get_daily_tokens(provider=provider_name)


def create_ai_provider(provider_name: str, settings: Settings) -> AIProvider:
    """Instantiate a concrete synchronous `AIProvider` for `provider_name`."""
    normalized = provider_name.strip().lower()
    if normalized == "groq":
        api_key = settings.groq_api_key.get_secret_value() if settings.groq_api_key else ""
        return GroqProvider(
            api_key=api_key,
            base_url=settings.groq_base_url,
            timeout_seconds=float(settings.ai_request_timeout_seconds),
        )
    if normalized == "openrouter":
        api_key = (
            settings.openrouter_api_key.get_secret_value()
            if settings.openrouter_api_key
            else ""
        )
        return OpenRouterProvider(
            api_key=api_key,
            base_url=settings.openrouter_base_url,
            timeout_seconds=float(settings.ai_request_timeout_seconds),
        )
    if normalized == "ollama":
        raise ValueError("OllamaProvider is deferred to v1.1 and not yet enabled.")
    raise ValueError(f"Unsupported AI provider: {provider_name!r}")


def _has_provider_credentials(provider_name: str, settings: Settings) -> bool:
    normalized = provider_name.strip().lower()
    if normalized == "groq":
        return bool(settings.groq_api_key and settings.groq_api_key.get_secret_value().strip())
    if normalized == "openrouter":
        return bool(
            settings.openrouter_api_key and settings.openrouter_api_key.get_secret_value().strip()
        )
    return False


def create_ai_service(
    settings: Settings,
    *,
    session_factory: sessionmaker[Session] | None = None,
) -> AIService:
    """Build an `AIService` with primary and optional free-tier fallback endpoints."""
    primary_provider = create_ai_provider(settings.ai_provider, settings)
    retry_policy = RetryPolicy(max_retries=settings.ai_max_retries)

    primary_endpoint = AIProviderEndpoint(
        provider=primary_provider,
        model=settings.ai_model,
        limiter=TokenBudgetLimiter(
            provider_name=primary_provider.provider_name,
            tokens_per_minute=settings.ai_tokens_per_minute_budget,
            daily_token_budget=settings.ai_daily_token_budget,
            initial_daily_tokens=_seed_daily_tokens(
                session_factory, provider_name=primary_provider.provider_name
            ),
        ),
        retry_policy=retry_policy,
    )

    fallback_endpoint: AIProviderEndpoint | None = None
    if settings.ai_fallback_enabled and settings.ai_fallback_provider:
        fb_name = settings.ai_fallback_provider
        if not _has_provider_credentials(fb_name, settings):
            logger.warning(
                "AI fallback provider %r is enabled but credentials are not set; "
                "running without fallback.",
                fb_name,
            )
        else:
            fallback_provider = create_ai_provider(fb_name, settings)
            fallback_endpoint = AIProviderEndpoint(
                provider=fallback_provider,
                model=settings.ai_fallback_model,
                limiter=TokenBudgetLimiter(
                    provider_name=fallback_provider.provider_name,
                    tokens_per_minute=settings.ai_fallback_tokens_per_minute_budget,
                    daily_token_budget=settings.ai_fallback_daily_token_budget,
                    initial_daily_tokens=_seed_daily_tokens(
                        session_factory, provider_name=fallback_provider.provider_name
                    ),
                ),
                retry_policy=retry_policy,
            )

    return AIService(
        primary=primary_endpoint,
        fallback=fallback_endpoint,
        cooldown_seconds=float(settings.ai_fallback_cooldown_seconds),
        session_factory=session_factory,
    )
