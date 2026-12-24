"""Abstract AI provider interface and shared response metadata models."""

from abc import ABC, abstractmethod
from types import TracebackType
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field


class AITokenUsage(BaseModel):
    """Token consumption reported (or estimated) for a single AI call."""

    model_config = ConfigDict(frozen=True)

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)

    @property
    def total_tokens(self) -> int:
        """Return total tokens consumed (input + output)."""
        return self.input_tokens + self.output_tokens


class AIResponseMeta(BaseModel):
    """Operational metadata describing which provider/model fulfilled a request."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    usage: AITokenUsage
    latency_ms: int = Field(default=0, ge=0)
    used_fallback: bool = False
    fallback_reason: str | None = None


class AIProvider(ABC):
    """Provider-agnostic contract implemented by Groq, OpenRouter, and future Ollama."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Stable lowercase provider identifier (e.g., `groq`, `openrouter`)."""
        raise NotImplementedError

    @property
    def last_usage(self) -> AITokenUsage | None:
        """Token usage observed on the most recent provider call, if reported."""
        return None

    @abstractmethod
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
        """Return a parsed structured response or raise a typed AIProviderError."""
        raise NotImplementedError

    @abstractmethod
    def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> str:
        """Return plain text output or raise a typed AIProviderError."""
        raise NotImplementedError

    def close(self) -> None:  # noqa: B027
        """Release underlying HTTP resources, if any (optional hook)."""

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
