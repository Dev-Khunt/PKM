"""OpenRouter AI provider strictly restricted to free-tier (`:free`) models."""

import httpx

from pkm.ai.providers.openai_compatible import OpenAICompatibleProvider
from pkm.domain.exceptions import AIProviderError


class OpenRouterProvider(OpenAICompatibleProvider):
    """Synchronous OpenRouter fallback provider (default: `z-ai/glm-5.3:free`)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_seconds: float = 90.0,
        referer: str = "https://github.com/local/pkm",
        app_title: str = "PKM",
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            provider_name="openrouter",
            api_key=api_key,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            extra_headers={
                "HTTP-Referer": referer,
                "X-Title": app_title,
            },
            client=client,
            transport=transport,
        )

    def _validate_model(self, model: str) -> None:
        """Defense-in-depth guard ensuring only `:free` OpenRouter models can be called."""
        super()._validate_model(model)
        if not model.endswith(":free"):
            raise AIProviderError(
                f"Refusing non-free OpenRouter model {model!r}; only ':free' models are allowed.",
                provider=self.provider_name,
                model=model,
                error_code="paid_model_disallowed",
            )
