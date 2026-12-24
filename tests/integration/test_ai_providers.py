"""Integration tests for mocked HTTP AI providers, OpenRouter free guard, and AIUsageRepository."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from pkm.ai.factory import create_ai_service
from pkm.ai.providers import GroqProvider, OpenRouterProvider
from pkm.config.settings import Settings
from pkm.database.repositories.operations import AIUsageRepository
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.exceptions import (
    AIAuthError,
    AIDailyBudgetExceededError,
    AIProviderError,
    AIRateLimitError,
    AITransientError,
)


def _setup_db(db_path: Path) -> str:
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")
    return db_url


def test_groq_provider_structured_output_and_json_object_fallback_caching() -> None:
    """GroqProvider falls back from json_schema to json_object on HTTP 400 and caches it."""
    seen_formats: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        fmt_type = body["response_format"]["type"]
        seen_formats.append(fmt_type)

        if fmt_type == "json_schema":
            return httpx.Response(
                400,
                json={"error": {"message": "json_schema not supported for this model"}},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"title": "WAL Mode"}\n```',
                        }
                    }
                ],
                "usage": {"prompt_tokens": 111, "completion_tokens": 22},
            },
        )

    transport = httpx.MockTransport(handler)
    with GroqProvider(api_key="gsk_testkey123456789012345", transport=transport) as provider:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
        }
        first = provider.generate_structured(
            system_prompt="Extract JSON",
            user_prompt="Hello",
            response_schema=schema,
            model="openai/gpt-oss-120b",
        )
        second = provider.generate_structured(
            system_prompt="Extract JSON",
            user_prompt="Hello again",
            response_schema=schema,
            model="openai/gpt-oss-120b",
        )

        assert first == {"title": "WAL Mode"}
        assert second == {"title": "WAL Mode"}
        assert provider.last_usage is not None
        assert provider.last_usage.input_tokens == 111
        assert provider.last_usage.output_tokens == 22
        # Call 1 tried json_schema -> 400 -> json_object; Call 2 went straight to json_object!
        assert seen_formats == ["json_schema", "json_object", "json_object"]


def test_openrouter_provider_headers_free_only_guard_and_error_mapping() -> None:
    """OpenRouterProvider sends required headers, blocks paid models, and maps HTTP errors."""
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        payload = json.loads(request.content.decode("utf-8"))
        prompt = payload["messages"][1]["content"]
        if prompt == "401":
            return httpx.Response(401, json={"error": {"message": "Invalid key"}})
        if prompt == "402":
            return httpx.Response(402, json={"error": {"message": "Insufficient credits"}})
        if prompt == "429":
            return httpx.Response(
                429,
                headers={"Retry-After": "12"},
                json={"error": {"message": "Rate limit exceeded"}},
            )
        if prompt == "503":
            return httpx.Response(503, json={"error": {"message": "Upstream down"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "GLM 5.3 free response"}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 15},
            },
        )

    transport = httpx.MockTransport(handler)
    with OpenRouterProvider(
        api_key="sk-or-v1-testkey12345678901234567890",
        transport=transport,
    ) as provider:
        # Defense-in-depth: paid OpenRouter model without `:free` must be rejected pre-request.
        with pytest.raises(AIProviderError, match=":free"):
            provider.generate_text(
                system_prompt="sys", user_prompt="hi", model="z-ai/glm-5.3"
            )

        text = provider.generate_text(
            system_prompt="sys", user_prompt="ok", model="z-ai/glm-5.3:free"
        )
        assert text == "GLM 5.3 free response"
        assert captured_headers.get("x-title") == "PKM"
        assert "http-referer" in captured_headers

        with pytest.raises(AIAuthError):
            provider.generate_text(
                system_prompt="sys", user_prompt="401", model="z-ai/glm-5.3:free"
            )
        with pytest.raises(AIDailyBudgetExceededError):
            provider.generate_text(
                system_prompt="sys", user_prompt="402", model="z-ai/glm-5.3:free"
            )
        with pytest.raises(AIRateLimitError) as rl_exc:
            provider.generate_text(
                system_prompt="sys", user_prompt="429", model="z-ai/glm-5.3:free"
            )
        assert rl_exc.value.retry_after_seconds == 12.0
        with pytest.raises(AITransientError):
            provider.generate_text(
                system_prompt="sys", user_prompt="503", model="z-ai/glm-5.3:free"
            )


def test_ai_usage_repository_and_factory_seed_per_provider_daily_budgets(
    tmp_path: Path,
) -> None:
    """AIUsageRepository tracks per-provider totals and factory seeds limiters from SQLite."""
    db_url = _setup_db(tmp_path / "factory.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session, session.begin():
            repo = AIUsageRepository(session)
            repo.record(
                provider="groq",
                model="openai/gpt-oss-120b",
                operation="extract",
                input_tokens=1_000,
                output_tokens=500,
                request_status="succeeded",
            )
            repo.record(
                provider="openrouter",
                model="z-ai/glm-5.3:free",
                operation="extract",
                input_tokens=400,
                output_tokens=100,
                request_status="succeeded",
            )

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            groq_api_key="gsk_test12345678901234567890",  # type: ignore[arg-type]
            openrouter_api_key="sk-or-v1-test12345678901234567890",  # type: ignore[arg-type]
            ai_daily_token_budget=10_000,
            ai_fallback_daily_token_budget=20_000,
            ai_fallback_model="z-ai/glm-5.3:free",
        )
        with create_ai_service(settings, session_factory=session_factory) as service:
            assert service._primary.limiter.daily_tokens_used == 1_500
            assert service._fallback is not None
            assert service._fallback.model == "z-ai/glm-5.3:free"
            assert service._fallback.limiter.daily_tokens_used == 500
    finally:
        engine.dispose()


def test_groq_json_validate_failed_recovers_via_failed_generation_and_plain_retry() -> None:
    """Groq HTTP 400 json_validate_failed repairs failed_generation or retries without mode."""
    seen_modes: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        rf = body.get("response_format")
        mode = rf.get("type") if isinstance(rf, dict) else None
        seen_modes.append(mode)
        user_msg = body["messages"][-1]["content"]

        if mode == "json_schema":
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        if mode == "json_object" and user_msg == "repairable":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "json_validate_failed",
                        "message": "Failed to validate JSON.",
                        "failed_generation": '```json\n{"action": "create_new"}\n```',
                    }
                },
            )
        if mode == "json_object" and user_msg == "truncated":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "json_validate_failed",
                        "message": "Failed to validate JSON.",
                        "failed_generation": '{"action": "create_new"',
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"action": "enrich_existing"}'}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    with GroqProvider(
        api_key="gsk_testkey12345678901234567890",
        transport=httpx.MockTransport(handler),
    ) as provider:
        repaired = provider.generate_structured(
            system_prompt="sys",
            user_prompt="repairable",
            response_schema={"type": "object"},
            model="openai/gpt-oss-120b",
        )
        assert repaired == {"action": "create_new"}

        retried = provider.generate_structured(
            system_prompt="sys",
            user_prompt="truncated",
            response_schema={"type": "object"},
            model="openai/gpt-oss-120b",
        )
        assert retried == {"action": "enrich_existing"}
        assert seen_modes == ["json_schema", "json_object", "json_object", None]
