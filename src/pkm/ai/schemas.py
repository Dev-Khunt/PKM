"""Structured AI result wrappers, JSON cleanup/repair, and Pydantic validation."""

import functools
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from pkm.ai.interfaces import AIResponseMeta
from pkm.domain.exceptions import AIStructuredOutputError

_CODE_FENCE_RE = re.compile(
    r"```(?:json)?\s*\n?([\s\S]*?)\n?```",
    flags=re.IGNORECASE,
)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


class StructuredAIResult[ModelT: BaseModel](BaseModel):
    """Validated structured model paired with provider execution metadata."""

    model_config = ConfigDict(frozen=True)

    data: ModelT
    meta: AIResponseMeta


class TextAIResult(BaseModel):
    """Plain text AI output paired with provider execution metadata."""

    model_config = ConfigDict(frozen=True)

    text: str
    meta: AIResponseMeta


def _extract_balanced_json_object(text: str) -> str | None:
    """Locate the first balanced `{ ... }` substring respecting JSON string escapes."""
    start = text.find("{")
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False

    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]

    return None


def _try_load_dict(candidate: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        return parsed
    return None


def extract_and_parse_json(
    raw_text: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Clean markdown wrappers/trailing commas and parse a JSON object dictionary."""
    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        raise AIStructuredOutputError(
            "AI response was empty when JSON object was expected.",
            provider=provider,
            model=model,
            error_code="empty_json_output",
        )

    candidates: list[str] = [cleaned]

    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match is not None:
        fenced_body = fence_match.group(1).strip()
        if fenced_body and fenced_body not in candidates:
            candidates.append(fenced_body)

    balanced = _extract_balanced_json_object(cleaned)
    if balanced is not None and balanced not in candidates:
        candidates.append(balanced)

    for candidate in candidates:
        parsed = _try_load_dict(candidate)
        if parsed is not None:
            return parsed

        repaired = _TRAILING_COMMA_RE.sub(r"\1", candidate)
        if repaired != candidate:
            parsed = _try_load_dict(repaired)
            if parsed is not None:
                return parsed

    raise AIStructuredOutputError(
        "Failed to parse a valid JSON object from AI response.",
        provider=provider,
        model=model,
        error_code="invalid_json",
    )


_STRIPPABLE_SCHEMA_KEYS: frozenset[str] = frozenset({"title", "description"})


def _strip_schema_metadata(node: Any) -> Any:
    """Recursively remove verbose Pydantic title/description metadata to save prompt tokens."""
    if isinstance(node, dict):
        return {
            key: _strip_schema_metadata(val)
            for key, val in node.items()
            if key not in _STRIPPABLE_SCHEMA_KEYS
        }
    if isinstance(node, list):
        return [_strip_schema_metadata(item) for item in node]
    return node


@functools.lru_cache(maxsize=64)
def get_compact_json_schema(schema_model: type[BaseModel]) -> dict[str, Any]:
    """Return a cached, token-compact JSON Schema for a Pydantic model."""
    raw_schema = schema_model.model_json_schema()
    compacted = _strip_schema_metadata(raw_schema)
    assert isinstance(compacted, dict)
    return compacted


def validate_structured_payload[ModelT: BaseModel](
    payload: dict[str, Any],
    schema_model: type[ModelT],
    *,
    provider: str | None = None,
    model: str | None = None,
) -> ModelT:
    """Validate a parsed dictionary against a strict Pydantic v2 model."""
    try:
        return schema_model.model_validate(payload)
    except ValidationError as exc:
        raise AIStructuredOutputError(
            f"AI structured output failed schema validation for {schema_model.__name__}: {exc}",
            provider=provider,
            model=model,
            error_code="schema_validation_failed",
        ) from exc
