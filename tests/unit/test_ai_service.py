"""Unit tests for JSON repair, MockAIProvider, and AIService automatic failover."""

from pathlib import Path
from typing import Any

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from pydantic import BaseModel

from pkm.ai.interfaces import AIProvider, AITokenUsage
from pkm.ai.prompts import ExtractionResponse
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.schemas import extract_and_parse_json, get_compact_json_schema
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.database.repositories.operations import AIUsageRepository
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.exceptions import (
    AIAuthError,
    AIDailyBudgetExceededError,
    AIRateLimitError,
    AIStructuredOutputError,
    AITransientError,
)


class _SamplePayload(BaseModel):
    topic: str
    score: int


class MockAIProvider(AIProvider):
    """Deterministic scripted AIProvider double for offline tests."""

    def __init__(
        self,
        *,
        name: str,
        outcomes: list[dict[str, Any] | str | Exception],
        usage: AITokenUsage | None = None,
    ) -> None:
        self._name = name
        self._outcomes = list(outcomes)
        self._default_usage = usage or AITokenUsage(input_tokens=100, output_tokens=50)
        self._last_usage: AITokenUsage | None = None
        self.calls: list[dict[str, Any]] = []

    @property
    def provider_name(self) -> str:
        return self._name

    @property
    def last_usage(self) -> AITokenUsage | None:
        return self._last_usage

    def _next(self, kind: str, model: str) -> Any:
        self.calls.append({"kind": kind, "model": model})
        self._last_usage = None
        outcome = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        self._last_usage = self._default_usage
        return outcome

    def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        result = self._next("structured", model)
        if isinstance(result, str):
            return extract_and_parse_json(result, provider=self._name, model=model)
        assert isinstance(result, dict)
        return result

    def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> str:
        result = self._next("text", model)
        return str(result)


def _endpoint(
    provider: AIProvider,
    *,
    model: str,
    daily_budget: int = 100_000,
    max_retries: int = 1,
) -> AIProviderEndpoint:
    return AIProviderEndpoint(
        provider=provider,
        model=model,
        limiter=TokenBudgetLimiter(
            provider_name=provider.provider_name,
            tokens_per_minute=0,
            daily_token_budget=daily_budget,
        ),
        retry_policy=RetryPolicy(max_retries=max_retries, base_delay_seconds=0.0),
    )


def test_extract_and_parse_json_repairs_fences_wrappers_and_trailing_commas() -> None:
    """JSON repair handles markdown code fences, prose wrappers, and trailing commas."""
    fenced = '```json\n{"topic": "WAL", "score": 5}\n```'
    assert extract_and_parse_json(fenced) == {"topic": "WAL", "score": 5}

    wrapped = 'Sure! Here is your JSON:\n{"topic": "WAL {mode}", "score": 5,}\nHope that helps!'
    assert extract_and_parse_json(wrapped) == {"topic": "WAL {mode}", "score": 5}

    with pytest.raises(AIStructuredOutputError):
        extract_and_parse_json("not valid json at all")

    with pytest.raises(AIStructuredOutputError):
        extract_and_parse_json("[1, 2, 3]")


def test_get_compact_json_schema_strips_verbose_metadata() -> None:
    """Compact schema strips Pydantic title/description bloat while keeping structure intact."""
    import json

    full_str = json.dumps(ExtractionResponse.model_json_schema(), separators=(",", ":"))
    compact = get_compact_json_schema(ExtractionResponse)
    compact_str = json.dumps(compact, separators=(",", ":"))

    assert '"title":' not in compact_str
    assert '"description":' not in compact_str
    assert len(compact_str) < len(full_str) * 0.75
    assert "knowledge_items" in compact["properties"]


def test_ai_service_uses_primary_when_healthy() -> None:
    """Healthy primary fulfills request without touching fallback."""
    primary_prov = MockAIProvider(name="groq", outcomes=[{"topic": "WAL", "score": 9}])
    fallback_prov = MockAIProvider(name="openrouter", outcomes=[{"topic": "Fallback", "score": 1}])

    service = AIService(
        primary=_endpoint(primary_prov, model="openai/gpt-oss-120b"),
        fallback=_endpoint(fallback_prov, model="z-ai/glm-5.3:free"),
        sleep=lambda _: None,
    )
    res = service.generate_structured(
        operation="extract",
        system_prompt="sys",
        user_prompt="user",
        schema_model=_SamplePayload,
    )

    assert res.data == _SamplePayload(topic="WAL", score=9)
    assert res.meta.provider == "groq"
    assert res.meta.model == "openai/gpt-oss-120b"
    assert res.meta.used_fallback is False
    assert len(primary_prov.calls) == 1
    assert len(fallback_prov.calls) == 0


def test_ai_service_smoothly_fails_over_on_429_with_cooldown_and_resumes() -> None:
    """On persistent 429, AIService fails over immediately, stays on fallback during cooldown."""
    now = [10.0]
    primary_prov = MockAIProvider(
        name="groq",
        outcomes=[
            AIRateLimitError("429", provider="groq", retry_after_seconds=5.0),
            AIRateLimitError("429 again", provider="groq", retry_after_seconds=5.0),
            {"topic": "PrimaryRecovered", "score": 10},
        ],
    )
    fallback_prov = MockAIProvider(
        name="openrouter",
        outcomes=[
            {"topic": "Chunk1Fallback", "score": 8},
            {"topic": "Chunk2Fallback", "score": 9},
        ],
    )
    service = AIService(
        primary=_endpoint(primary_prov, model="openai/gpt-oss-120b", max_retries=1),
        fallback=_endpoint(fallback_prov, model="z-ai/glm-5.3:free"),
        cooldown_seconds=30.0,
        clock=lambda: now[0],
        sleep=lambda _: None,
    )

    # Chunk 1: primary fails 429 (2 tries), immediately completes on OpenRouter fallback.
    r1 = service.generate_structured(
        operation="extract",
        system_prompt="sys",
        user_prompt="chunk 1",
        schema_model=_SamplePayload,
    )
    assert r1.data.topic == "Chunk1Fallback"
    assert r1.meta.provider == "openrouter"
    assert r1.meta.model == "z-ai/glm-5.3:free"
    assert r1.meta.used_fallback is True
    assert service.using_fallback is True
    assert len(primary_prov.calls) == 2

    # Chunk 2 during cooldown: goes straight to OpenRouter without wasting calls on primary.
    now[0] = 20.0
    r2 = service.generate_structured(
        operation="extract",
        system_prompt="sys",
        user_prompt="chunk 2",
        schema_model=_SamplePayload,
    )
    assert r2.data.topic == "Chunk2Fallback"
    assert r2.meta.used_fallback is True
    assert len(primary_prov.calls) == 2
    assert len(fallback_prov.calls) == 2

    # Chunk 3 after cooldown expires: primary resumes smoothly.
    now[0] = 50.0
    r3 = service.generate_structured(
        operation="extract",
        system_prompt="sys",
        user_prompt="chunk 3",
        schema_model=_SamplePayload,
    )
    assert r3.data.topic == "PrimaryRecovered"
    assert r3.meta.provider == "groq"
    assert r3.meta.used_fallback is False


def test_ai_service_sticky_failover_on_quota_exhaustion_and_persists_usage(
    tmp_path: Path,
) -> None:
    """When primary daily quota finishes, remaining work stays on OpenRouter and logs usage."""
    db_url = f"sqlite:///{tmp_path / 'ai_usage.db'}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        primary_prov = MockAIProvider(name="groq", outcomes=[{"topic": "Never", "score": 0}])
        fallback_prov = MockAIProvider(
            name="openrouter",
            outcomes=[
                {"topic": "ContinuedChunk1", "score": 7},
                {"topic": "ContinuedChunk2", "score": 8},
            ],
            usage=AITokenUsage(input_tokens=120, output_tokens=80),
        )
        # Primary daily budget (100) is lower than request estimate -> triggers budget exceeded.
        service = AIService(
            primary=_endpoint(primary_prov, model="openai/gpt-oss-120b", daily_budget=100),
            fallback=_endpoint(fallback_prov, model="z-ai/glm-5.3:free", daily_budget=50_000),
            session_factory=session_factory,
            sleep=lambda _: None,
        )

        r1 = service.generate_structured(
            operation="extract",
            system_prompt="sys",
            user_prompt="chunk 1",
            schema_model=_SamplePayload,
        )
        r2 = service.generate_structured(
            operation="extract",
            system_prompt="sys",
            user_prompt="chunk 2",
            schema_model=_SamplePayload,
        )

        assert r1.data.topic == "ContinuedChunk1"
        assert r2.data.topic == "ContinuedChunk2"
        assert r1.meta.used_fallback is True
        assert r2.meta.used_fallback is True
        assert len(primary_prov.calls) == 0
        assert len(fallback_prov.calls) == 2

        with session_factory() as session:
            usage_repo = AIUsageRepository(session)
            rows = usage_repo.list_recent()
            assert len(rows) == 3  # 1 failed primary budget check + 2 succeeded OpenRouter calls
            assert usage_repo.get_daily_tokens(provider="openrouter") == 400
            assert usage_repo.get_daily_tokens(provider="groq") == 0
    finally:
        engine.dispose()


def test_ai_service_fails_over_on_auth_transient_and_schema_error_and_raises_if_both_fail() -> None:
    """Auth, transient, and schema errors fail over; dual failure chains exceptions cleanly."""
    for err in (
        AIAuthError("bad key", provider="groq", status_code=401),
        AITransientError("timeout", provider="groq"),
        AIStructuredOutputError("bad json", provider="groq"),
    ):
        primary_prov = MockAIProvider(name="groq", outcomes=[err])
        fallback_prov = MockAIProvider(name="openrouter", outcomes=["fallback text"])
        service = AIService(
            primary=_endpoint(primary_prov, model="openai/gpt-oss-120b", max_retries=0),
            fallback=_endpoint(fallback_prov, model="z-ai/glm-5.3:free", max_retries=0),
            sleep=lambda _: None,
        )
        res = service.generate_text(operation="summarize", system_prompt="s", user_prompt="u")
        assert res.text == "fallback text"
        assert res.meta.used_fallback is True

    # Both primary and fallback fail -> raises fallback error chained to primary error.
    primary_fail = MockAIProvider(
        name="groq", outcomes=[AIDailyBudgetExceededError("groq cap", provider="groq")]
    )
    fallback_fail = MockAIProvider(
        name="openrouter", outcomes=[AIRateLimitError("or 429", provider="openrouter")]
    )
    dual_service = AIService(
        primary=_endpoint(primary_fail, model="openai/gpt-oss-120b", max_retries=0),
        fallback=_endpoint(fallback_fail, model="z-ai/glm-5.3:free", max_retries=0),
        sleep=lambda _: None,
    )
    with pytest.raises(AIRateLimitError) as exc_info:
        dual_service.generate_text(operation="summarize", system_prompt="s", user_prompt="u")
    assert isinstance(exc_info.value.__cause__, AIDailyBudgetExceededError)
