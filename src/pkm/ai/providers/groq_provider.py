"""GroqCloud AI provider backed by the OpenAI-compatible Chat Completions API."""

import httpx

from pkm.ai.providers.openai_compatible import OpenAICompatibleProvider


class GroqProvider(OpenAICompatibleProvider):
    """Synchronous GroqCloud provider (default primary: `openai/gpt-oss-120b`)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.groq.com/openai/v1",
        timeout_seconds: float = 90.0,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            provider_name="groq",
            api_key=api_key,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            client=client,
            transport=transport,
        )
