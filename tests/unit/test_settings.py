"""Unit tests for application settings validation."""

import pytest
from pydantic import ValidationError

from pkm.config.settings import Settings


def test_default_settings_load_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defaults should produce a valid Settings instance without a .env file."""
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.app_env == "development"
    assert settings.app_timezone == "Asia/Kolkata"
    assert settings.ai_provider == "groq"
    assert settings.chatgpt_top_n_conversations == 5
    assert settings.groq_api_key is None


def test_invalid_timezone_raises_validation_error() -> None:
    """An unknown IANA timezone must fail fast at startup."""
    with pytest.raises(ValidationError, match="Invalid IANA timezone"):
        Settings(_env_file=None, app_timezone="Mars/Olympus")  # type: ignore[call-arg]


def test_negative_token_budget_raises_validation_error() -> None:
    """Negative token budgets must be rejected."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ai_daily_token_budget=-1)  # type: ignore[call-arg]


def test_groq_api_key_is_masked_in_repr() -> None:
    """SecretStr must not expose raw API keys in string representations."""
    settings = Settings(_env_file=None, groq_api_key="gsk_supersecretkey12345")  # type: ignore[call-arg,arg-type]

    assert "gsk_supersecretkey12345" not in repr(settings)
    assert settings.groq_api_key is not None
    assert settings.groq_api_key.get_secret_value() == "gsk_supersecretkey12345"


def test_exclusion_keywords_accept_blank_csv_and_json() -> None:
    """Exclusion keywords parse cleanly from blank, CSV, and JSON array values."""
    blank = Settings(_env_file=None, eligibility_exclusion_keywords="")  # type: ignore[call-arg,arg-type]
    csv = Settings(_env_file=None, eligibility_exclusion_keywords="bank, medical , , tax")  # type: ignore[call-arg,arg-type]
    json_list = Settings(_env_file=None, eligibility_exclusion_keywords='["payroll", "passport"]')  # type: ignore[call-arg,arg-type]

    assert blank.eligibility_exclusion_keywords == []
    assert csv.eligibility_exclusion_keywords == ["bank", "medical", "tax"]
    assert json_list.eligibility_exclusion_keywords == ["payroll", "passport"]


def test_redaction_extra_patterns_preserve_commas_and_reject_invalid_regex() -> None:
    """Regex quantifiers with commas are not split; invalid regexes fail validation."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        redaction_extra_patterns=r"EMP-[0-9]{5,10}" + "\n" + r"REF-[A-Z]{2,4}",  # type: ignore[arg-type]
    )
    assert settings.redaction_extra_patterns == [r"EMP-[0-9]{5,10}", r"REF-[A-Z]{2,4}"]

    with pytest.raises(ValidationError, match="Invalid regex in REDACTION_EXTRA_PATTERNS"):
        Settings(_env_file=None, redaction_extra_patterns=["(unclosed"])  # type: ignore[call-arg]


def test_openrouter_models_enforce_free_tier_only() -> None:
    """OpenRouter primary or fallback models must carry `:free`; paid IDs fail fast."""
    ok = Settings(
        _env_file=None,  # type: ignore[call-arg]
        ai_fallback_enabled=True,
        ai_fallback_provider="openrouter",
        ai_fallback_model="z-ai/glm-5.3:free",
    )
    assert ok.ai_fallback_model == "z-ai/glm-5.3:free"

    with pytest.raises(ValidationError, match=":free"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            ai_fallback_enabled=True,
            ai_fallback_provider="openrouter",
            ai_fallback_model="z-ai/glm-5.3",
        )

    with pytest.raises(ValidationError, match=":free"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            ai_provider="openrouter",
            ai_model="z-ai/glm-5.3",
        )


def test_ignore_conversation_ids_accepts_raw_ids_and_urls_and_hides_from_repr() -> None:
    """Ignored chat IDs parse from CSV/URLs/JSON, validate safely, and stay hidden in repr."""
    blank = Settings(_env_file=None, chatgpt_ignore_conversation_ids="")  # type: ignore[call-arg,arg-type]
    assert blank.chatgpt_ignore_conversation_ids == []

    mixed = Settings(
        _env_file=None,  # type: ignore[call-arg]
        chatgpt_ignore_conversation_ids=(  # type: ignore[arg-type]
            "https://chatgpt.com/c/67a1b2c3-news-1?model=gpt-4o, "
            "67a1b2c3-news-2, "
            "67A1B2C3-NEWS-1"
        ),
    )
    assert mixed.chatgpt_ignore_conversation_ids == [
        "67a1b2c3-news-1",
        "67a1b2c3-news-2",
    ]
    # Must not leak private ignored conversation IDs via repr().
    assert "67a1b2c3-news-1" not in repr(mixed)
    assert "67a1b2c3-news-2" not in repr(mixed)

    with pytest.raises(ValidationError, match="CHATGPT_IGNORE_CONVERSATION_IDS"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            chatgpt_ignore_conversation_ids="invalid id with spaces!",  # type: ignore[arg-type]
        )

