"""Shared synchronous OpenAI-compatible Chat Completions provider via httpx."""

import json
import logging
from typing import Any

import httpx

from pkm.ai.interfaces import AIProvider, AITokenUsage
from pkm.ai.schemas import extract_and_parse_json
from pkm.domain.exceptions import (
    AIAuthError,
    AIDailyBudgetExceededError,
    AIProviderError,
    AIRateLimitError,
    AIStructuredOutputError,
    AITransientError,
)

logger = logging.getLogger(__name__)


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        parsed = float(header_value.strip())
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _extract_error_meta(response: httpx.Response) -> tuple[str, str | None, str | None]:
    """Return `(detail_message, upstream_code, failed_generation)` from an error response."""
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()
        return (text[:300] if text else f"HTTP {response.status_code}"), None, None

    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            code = err.get("code")
            failed_gen = err.get("failed_generation")
            detail = (
                msg.strip()[:300]
                if isinstance(msg, str) and msg.strip()
                else f"HTTP {response.status_code}"
            )
            code_str = code.strip() if isinstance(code, str) and code.strip() else None
            failed_str = (
                failed_gen if isinstance(failed_gen, str) and failed_gen.strip() else None
            )
            return detail, code_str, failed_str
        if isinstance(err, str) and err.strip():
            return err.strip()[:300], None, None
    return f"HTTP {response.status_code}", None, None


def _extract_error_detail(response: httpx.Response) -> str:
    detail, _, _ = _extract_error_meta(response)
    return detail


def _extract_message_content(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Missing 'choices' in chat completion response.")

    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("Invalid choice entry in chat completion response.")

    message = first.get("message")
    if not isinstance(message, dict):
        raise ValueError("Missing 'message' in chat completion choice.")

    content = message.get("content")
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)

    raise ValueError("Unsupported or empty 'message.content' in chat completion response.")


def _extract_usage(data: dict[str, Any]) -> AITokenUsage:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return AITokenUsage()
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    return AITokenUsage(
        input_tokens=int(prompt_tokens) if isinstance(prompt_tokens, (int, float)) else 0,
        output_tokens=int(completion_tokens) if isinstance(completion_tokens, (int, float)) else 0,
    )


class OpenAICompatibleProvider(AIProvider):
    """Synchronous Chat Completions client shared by Groq and OpenRouter providers."""

    def __init__(
        self,
        *,
        provider_name: str,
        api_key: str,
        base_url: str,
        timeout_seconds: float = 90.0,
        extra_headers: dict[str, str] | None = None,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._provider_name = provider_name
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._extra_headers = dict(extra_headers or {})
        self._last_usage: AITokenUsage | None = None
        self._last_failed_generation: str | None = None
        self._json_object_only_models: set[str] = set()

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.Client(
                timeout=httpx.Timeout(timeout_seconds),
                transport=transport,
            )
            self._owns_client = True

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def last_usage(self) -> AITokenUsage | None:
        return self._last_usage

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _validate_model(self, model: str) -> None:
        """Hook for subclasses (e.g., free-tier enforcement on OpenRouter)."""
        if not model.strip():
            raise AIProviderError(
                "Model identifier must not be empty.",
                provider=self._provider_name,
                error_code="invalid_model",
            )

    def _build_headers(self) -> dict[str, str]:
        if not self._api_key:
            raise AIAuthError(
                f"API key is missing for provider {self._provider_name!r}.",
                provider=self._provider_name,
                error_code="missing_api_key",
            )
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        headers.update(self._extra_headers)
        return headers

    def _post_chat_completions(self, payload: dict[str, Any], *, model: str) -> dict[str, Any]:
        self._last_usage = None
        self._last_failed_generation = None
        self._validate_model(model)
        headers = self._build_headers()
        url = f"{self._base_url}/chat/completions"

        try:
            response = self._client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise AITransientError(
                f"Request to {self._provider_name} timed out.",
                provider=self._provider_name,
                model=model,
                error_code="timeout",
            ) from exc
        except httpx.TransportError as exc:
            raise AITransientError(
                f"Network transport error calling {self._provider_name}: {type(exc).__name__}",
                provider=self._provider_name,
                model=model,
                error_code="transport_error",
            ) from exc

        status = response.status_code
        if status in (401, 403):
            raise AIAuthError(
                f"Authentication failed for {self._provider_name}: "
                f"{_extract_error_detail(response)}",
                provider=self._provider_name,
                model=model,
                status_code=status,
                error_code="auth_failed",
            )
        if status == 402:
            raise AIDailyBudgetExceededError(
                f"Provider quota/credits exhausted for {self._provider_name}: "
                f"{_extract_error_detail(response)}",
                provider=self._provider_name,
                model=model,
                status_code=status,
                error_code="quota_exhausted",
            )
        if status == 429:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            raise AIRateLimitError(
                f"Rate limited by {self._provider_name}: {_extract_error_detail(response)}",
                provider=self._provider_name,
                model=model,
                status_code=status,
                error_code="rate_limited",
                retry_after_seconds=retry_after,
            )
        if status == 408 or status >= 500:
            raise AITransientError(
                f"Transient HTTP {status} from {self._provider_name}: "
                f"{_extract_error_detail(response)}",
                provider=self._provider_name,
                model=model,
                status_code=status,
                error_code=f"http_{status}",
            )
        if status >= 400:
            detail, upstream_code, failed_gen = _extract_error_meta(response)
            self._last_failed_generation = failed_gen
            is_json_validate_failed = (
                upstream_code == "json_validate_failed"
                or "failed to validate json" in detail.lower()
            )
            raise AIProviderError(
                f"HTTP {status} from {self._provider_name}: {detail}",
                provider=self._provider_name,
                model=model,
                status_code=status,
                error_code="json_validate_failed" if is_json_validate_failed else f"http_{status}",
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise AIStructuredOutputError(
                f"Non-JSON HTTP body returned by {self._provider_name}.",
                provider=self._provider_name,
                model=model,
                status_code=status,
                error_code="invalid_http_json",
            ) from exc

        if not isinstance(body, dict):
            raise AIStructuredOutputError(
                f"Unexpected JSON root returned by {self._provider_name}.",
                provider=self._provider_name,
                model=model,
                status_code=status,
                error_code="invalid_http_json",
            )
        self._last_usage = _extract_usage(body)
        return body

    def _build_payload(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float | None,
        max_output_tokens: int | None,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_output_tokens is not None:
            payload["max_tokens"] = max_output_tokens
        if response_format is not None:
            payload["response_format"] = response_format
        return payload

    def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> str:
        payload = self._build_payload(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=model,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        body = self._post_chat_completions(payload, model=model)
        try:
            return _extract_message_content(body)
        except ValueError as exc:
            raise AIStructuredOutputError(
                str(exc),
                provider=self._provider_name,
                model=model,
                error_code="missing_content",
            ) from exc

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
        use_json_object = model in self._json_object_only_models

        if not use_json_object:
            strict_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_response",
                    "strict": True,
                    "schema": response_schema,
                },
            }
            payload = self._build_payload(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                response_format=strict_format,
            )
            try:
                body = self._post_chat_completions(payload, model=model)
            except AIProviderError as exc:
                if exc.status_code in (400, 422):
                    logger.info(
                        "Model %s on %s rejected json_schema (HTTP %s); caching json_object mode.",
                        model,
                        self._provider_name,
                        exc.status_code,
                    )
                    self._json_object_only_models.add(model)
                    use_json_object = True
                else:
                    raise

        if use_json_object:
            schema_json = json.dumps(response_schema, separators=(",", ":"), sort_keys=True)
            augmented_system = (
                f"{system_prompt}\n\n"
                f"Respond with ONLY a valid JSON object matching this JSON Schema:\n{schema_json}"
            )
            fallback_payload = self._build_payload(
                system_prompt=augmented_system,
                user_prompt=user_prompt,
                model=model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                response_format={"type": "json_object"},
            )
            try:
                body = self._post_chat_completions(fallback_payload, model=model)
            except AIProviderError as exc:
                if exc.error_code != "json_validate_failed":
                    raise
                if self._last_failed_generation:
                    try:
                        return extract_and_parse_json(
                            self._last_failed_generation,
                            provider=self._provider_name,
                            model=model,
                        )
                    except AIStructuredOutputError:
                        pass
                logger.warning(
                    "Model %s on %s failed server-side json_object validation; "
                    "retrying once without response_format using local JSON repair.",
                    model,
                    self._provider_name,
                )
                plain_payload = self._build_payload(
                    system_prompt=augmented_system,
                    user_prompt=user_prompt,
                    model=model,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                    response_format=None,
                )
                body = self._post_chat_completions(plain_payload, model=model)

        try:
            raw_content = _extract_message_content(body)
        except ValueError as exc:
            raise AIStructuredOutputError(
                str(exc),
                provider=self._provider_name,
                model=model,
                error_code="missing_content",
            ) from exc

        return extract_and_parse_json(
            raw_content,
            provider=self._provider_name,
            model=model,
        )
