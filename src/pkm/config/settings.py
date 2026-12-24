"""Application settings validated via pydantic-settings."""

import json
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from pkm.domain.enums import Platform


class AccountConfig(BaseModel):
    """Configuration for a single external AI chat account."""

    account_key: str
    platform: Platform
    display_name: str
    profile_dir: Path
    enabled: bool = True


class Settings(BaseSettings):
    """Typed application configuration loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "production", "test"] = "development"
    app_timezone: str = "Asia/Kolkata"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    database_url: str = "sqlite:///./data/database/pkm.db"

    ai_provider: Literal["groq", "openrouter", "ollama"] = "groq"
    ai_model: str = "openai/gpt-oss-120b"
    groq_api_key: SecretStr | None = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    openrouter_api_key: SecretStr | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    ai_request_timeout_seconds: int = Field(default=90, ge=1)
    ai_max_retries: int = Field(default=3, ge=0)
    ai_daily_token_budget: int = Field(default=150_000, ge=0)
    ai_tokens_per_minute_budget: int = Field(default=6_500, ge=0)
    ai_fallback_enabled: bool = True
    ai_fallback_provider: Literal["groq", "openrouter", "ollama"] | None = "openrouter"
    ai_fallback_model: str = "z-ai/glm-5.3:free"
    ai_fallback_daily_token_budget: int = Field(default=300_000, ge=0)
    ai_fallback_tokens_per_minute_budget: int = Field(default=20_000, ge=0)
    ai_fallback_cooldown_seconds: int = Field(default=60, ge=0)

    google_sheets_enabled: bool = True
    google_sheets_spreadsheet_id: str | None = None
    google_application_credentials: Path = Path("./secrets/google-service-account.json")

    chatgpt_base_url: str = "https://chatgpt.com"
    chatgpt_account_a_profile: Path = Path("./browser_profiles/account_a")
    chatgpt_account_b_profile: Path = Path("./browser_profiles/account_b")
    chatgpt_top_n_conversations: int = Field(default=5, ge=1, le=50)
    chatgpt_ignore_conversation_ids: Annotated[list[str], NoDecode] = Field(
        default_factory=list, repr=False
    )
    chatgpt_headless: bool = False
    browser_timeout_ms: int = Field(default=20_000, ge=1_000)
    diagnostics_dir: Path = Path("./logs/diagnostics")

    redaction_extra_patterns: Annotated[list[str], NoDecode] = Field(default_factory=list)
    eligibility_exclusion_keywords: Annotated[list[str], NoDecode] = Field(default_factory=list)
    eligibility_min_total_chars: int = Field(default=120, ge=0)
    eligibility_min_assistant_chars: int = Field(default=80, ge=0)
    chunk_max_tokens: int = Field(default=3_000, ge=200)

    @field_validator("chatgpt_ignore_conversation_ids", mode="before")
    @classmethod
    def parse_ignore_conversation_ids(cls, value: Any) -> list[str]:
        """Accept blank, CSV, JSON array, or full ChatGPT `/c/<id>` URLs and normalize to IDs."""
        if value is None:
            return []
        raw_items: list[str]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("CHATGPT_IGNORE_CONVERSATION_IDS JSON must be a list.")
                raw_items = [str(item).strip() for item in parsed if str(item).strip()]
            else:
                raw_items = [
                    part.strip()
                    for line in stripped.splitlines()
                    for part in line.split(",")
                    if part.strip()
                ]
        elif isinstance(value, (list, tuple, set)):
            raw_items = [str(item).strip() for item in value if str(item).strip()]
        else:
            raise ValueError("CHATGPT_IGNORE_CONVERSATION_IDS must be a list or string.")

        chat_url_re = re.compile(r"/c/([A-Za-z0-9-]+)")
        raw_id_re = re.compile(r"^[A-Za-z0-9-]+$")
        normalized: list[str] = []
        seen: set[str] = set()
        for idx, item in enumerate(raw_items):
            url_match = chat_url_re.search(item)
            chat_id = url_match.group(1) if url_match else item
            if not raw_id_re.fullmatch(chat_id):
                raise ValueError(
                    f"Invalid conversation ID entry at index {idx} in "
                    "CHATGPT_IGNORE_CONVERSATION_IDS."
                )
            key = chat_id.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(chat_id)
        return normalized

    @field_validator("eligibility_exclusion_keywords", mode="before")
    @classmethod
    def parse_exclusion_keywords(cls, value: Any) -> list[str]:
        """Accept blank, comma-separated, JSON array, or list values."""
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("ELIGIBILITY_EXCLUSION_KEYWORDS JSON must be a list.")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in stripped.split(",") if item.strip()]
        if isinstance(value, (list, tuple)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("ELIGIBILITY_EXCLUSION_KEYWORDS must be a list or string.")

    @field_validator("redaction_extra_patterns", mode="before")
    @classmethod
    def parse_redaction_patterns(cls, value: Any) -> list[str]:
        """Accept blank, newline-separated, JSON array, or list values without splitting commas."""
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("REDACTION_EXTRA_PATTERNS JSON must be a list.")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [line.strip() for line in stripped.splitlines() if line.strip()]
        if isinstance(value, (list, tuple)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("REDACTION_EXTRA_PATTERNS must be a list or string.")

    @field_validator("redaction_extra_patterns", mode="after")
    @classmethod
    def validate_redaction_patterns(cls, value: list[str]) -> list[str]:
        """Fail fast at startup if any configured extra redaction regex is invalid."""
        for idx, pattern in enumerate(value):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"Invalid regex in REDACTION_EXTRA_PATTERNS at index {idx}: {exc}"
                ) from exc
        return value

    @field_validator("app_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        """Ensure the configured timezone is a valid IANA zone."""
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid IANA timezone: {value!r}") from exc
        return value

    @model_validator(mode="after")
    def validate_free_openrouter_models(self) -> Self:
        """Enforce free-tier `:free` OpenRouter models only (no paid models)."""
        if self.ai_provider == "openrouter" and not self.ai_model.endswith(":free"):
            raise ValueError(
                "OpenRouter models must use the ':free' suffix (paid models are disabled)."
            )
        if (
            self.ai_fallback_enabled
            and self.ai_fallback_provider == "openrouter"
            and not self.ai_fallback_model.endswith(":free")
        ):
            raise ValueError(
                "OpenRouter fallback models must use the ':free' suffix (paid models are disabled)."
            )
        return self

    def get_account_configs(self) -> list[AccountConfig]:
        """Return configured chat accounts driven purely from settings."""
        return [
            AccountConfig(
                account_key="account_a",
                platform=Platform.CHATGPT,
                display_name="ChatGPT Account A",
                profile_dir=self.chatgpt_account_a_profile,
                enabled=True,
            ),
            AccountConfig(
                account_key="account_b",
                platform=Platform.CHATGPT,
                display_name="ChatGPT Account B",
                profile_dir=self.chatgpt_account_b_profile,
                enabled=True,
            ),
        ]


def get_settings() -> Settings:
    """Load and validate application settings from the environment."""
    return Settings()
