"""Deterministic pre-AI secret and sensitive data redaction."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from pkm.domain.models import NormalizedConversation, NormalizedMessage
from pkm.normalization.hashing import compute_conversation_hash, compute_message_hash

ReplacementSpec = str | Callable[[re.Match[str]], str]


@dataclass(frozen=True, slots=True)
class RedactionRule:
    """Compiled regex redaction rule with a human-readable rule identifier."""

    name: str
    pattern: re.Pattern[str]
    replacement: ReplacementSpec


class RedactionResult(BaseModel):
    """Outcome of running deterministic secret redaction on a text value."""

    model_config = ConfigDict(frozen=True)

    text: str
    redaction_count: int = Field(ge=0)
    matched_rules: dict[str, int] = Field(default_factory=dict)

    @property
    def was_redacted(self) -> bool:
        """Return True if at least one secret pattern was masked."""
        return self.redaction_count > 0


_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "[redacted",
    "<",
    "${",
    "os.environ",
    "process.env",
    "your_",
    "example",
    "changeme",
    "placeholder",
    "dummy",
    "test_",
    "xxxx",
)


def _is_placeholder_value(value: str) -> bool:
    """Skip obvious documentation placeholders so technical examples stay readable."""
    lowered = value.strip().lower()
    if lowered.startswith(_PLACEHOLDER_PREFIXES):
        return True
    return len(set(lowered)) == 1 and lowered[0] in {"x", "*", "."}


def _replace_generic_assignment(match: re.Match[str]) -> str:
    prefix, value, suffix = match.group(1), match.group(2), match.group(3)
    if _is_placeholder_value(value):
        return match.group(0)
    return f"{prefix}[REDACTED:SECRET]{suffix}"


def _build_default_rules() -> tuple[RedactionRule, ...]:
    """Build ordered, linear-time built-in secret redaction rules."""
    return (
        RedactionRule(
            name="private_key_block",
            pattern=re.compile(
                r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
                r"[\s\S]*?"
                r"-----END [A-Z0-9 ]*PRIVATE KEY-----"
            ),
            replacement="[REDACTED:PRIVATE_KEY]",
        ),
        RedactionRule(
            name="database_uri_password",
            pattern=re.compile(
                r"\b(postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|"
                r"redis|rediss|amqp|amqps|mssql)"
                r"://([^:\s/@]+):([^@\s/]+)@"
            ),
            replacement=r"\1://\2:[REDACTED:DB_PASSWORD]@",
        ),
        # Match Anthropic & OpenRouter keys before general OpenAI `sk-` keys.
        RedactionRule(
            name="anthropic_api_key",
            pattern=re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
            replacement="[REDACTED:ANTHROPIC_KEY]",
        ),
        RedactionRule(
            name="openrouter_api_key",
            pattern=re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{20,}\b"),
            replacement="[REDACTED:OPENROUTER_KEY]",
        ),
        RedactionRule(
            name="openai_api_key",
            pattern=re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}\b"),
            replacement="[REDACTED:OPENAI_KEY]",
        ),
        RedactionRule(
            name="groq_api_key",
            pattern=re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
            replacement="[REDACTED:GROQ_KEY]",
        ),
        RedactionRule(
            name="github_token",
            pattern=re.compile(
                r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"
                r"|github_pat_[A-Za-z0-9_]{20,})\b"
            ),
            replacement="[REDACTED:GITHUB_TOKEN]",
        ),
        RedactionRule(
            name="google_api_key",
            pattern=re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
            replacement="[REDACTED:GOOGLE_API_KEY]",
        ),
        RedactionRule(
            name="google_oauth_token",
            pattern=re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}\b"),
            replacement="[REDACTED:GOOGLE_OAUTH_TOKEN]",
        ),
        RedactionRule(
            name="slack_token",
            pattern=re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
            replacement="[REDACTED:SLACK_TOKEN]",
        ),
        RedactionRule(
            name="aws_access_key",
            pattern=re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
            replacement="[REDACTED:AWS_ACCESS_KEY]",
        ),
        RedactionRule(
            name="huggingface_token",
            pattern=re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
            replacement="[REDACTED:HF_TOKEN]",
        ),
        RedactionRule(
            name="stripe_key",
            pattern=re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}\b"),
            replacement="[REDACTED:STRIPE_KEY]",
        ),
        RedactionRule(
            name="jwt_token",
            pattern=re.compile(
                r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
            ),
            replacement="[REDACTED:JWT]",
        ),
        RedactionRule(
            name="bearer_token",
            pattern=re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}"),
            replacement=r"\1[REDACTED:BEARER_TOKEN]",
        ),
        RedactionRule(
            name="basic_auth_header",
            pattern=re.compile(r"(?i)\b(Basic\s+)[A-Za-z0-9+/=]{16,}"),
            replacement=r"\1[REDACTED:BASIC_AUTH]",
        ),
        RedactionRule(
            name="generic_secret_assignment",
            pattern=re.compile(
                r"(?i)\b((?:api[_-]?key|secret[_-]?key|access[_-]?token|"
                r"refresh[_-]?token|auth[_-]?token|bot[_-]?token|signing[_-]?secret|"
                r"client[_-]?secret|password|passwd|pwd)"
                r"\s*[:=]\s*[\"']?)([^\s\"'`,;&}\])]{8,})([\"']?)"
            ),
            replacement=_replace_generic_assignment,
        ),
    )


_DEFAULT_RULES: tuple[RedactionRule, ...] = _build_default_rules()


class SecretRedactor:
    """Deterministically mask secrets and sensitive patterns prior to external AI calls."""

    def __init__(
        self,
        *,
        extra_patterns: Sequence[str] = (),
        extra_literals: Sequence[str] = (),
    ) -> None:
        rules: list[RedactionRule] = list(_DEFAULT_RULES)

        for idx, raw_pattern in enumerate(extra_patterns):
            cleaned = raw_pattern.strip()
            if not cleaned:
                continue
            try:
                compiled = re.compile(cleaned)
            except re.error as exc:
                raise ValueError(f"Invalid redaction regex at index {idx}: {exc}") from exc
            rules.append(
                RedactionRule(
                    name=f"custom_pattern_{idx}",
                    pattern=compiled,
                    replacement="[REDACTED:SENSITIVE]",
                )
            )

        for idx, raw_literal in enumerate(extra_literals):
            cleaned = raw_literal.strip()
            if not cleaned:
                continue
            rules.append(
                RedactionRule(
                    name=f"custom_literal_{idx}",
                    pattern=re.compile(re.escape(cleaned), flags=re.IGNORECASE),
                    replacement="[REDACTED:SENSITIVE]",
                )
            )

        self._rules: tuple[RedactionRule, ...] = tuple(rules)

    def redact_text(self, text: str) -> RedactionResult:
        """Apply all redaction rules to `text` without logging any matched secret values."""
        if not text:
            return RedactionResult(text=text, redaction_count=0, matched_rules={})

        current = text
        matched_rules: dict[str, int] = {}
        total_count = 0

        for rule in self._rules:
            rule_hits = 0

            def _apply(
                match: re.Match[str],
                _replacement: ReplacementSpec = rule.replacement,
            ) -> str:
                nonlocal rule_hits
                original = match.group(0)
                if callable(_replacement):
                    substituted = _replacement(match)
                else:
                    substituted = match.expand(_replacement)
                if substituted != original:
                    rule_hits += 1
                return substituted

            current = rule.pattern.sub(_apply, current)
            if rule_hits > 0:
                matched_rules[rule.name] = rule_hits
                total_count += rule_hits

        return RedactionResult(
            text=current,
            redaction_count=total_count,
            matched_rules=matched_rules,
        )

    def redact_conversation(
        self, conversation: NormalizedConversation
    ) -> tuple[NormalizedConversation, dict[str, int]]:
        """Return a redacted copy of `conversation` with aggregate rule match counts."""
        counts: dict[str, int] = {}

        title_result = self.redact_text(conversation.title)
        for rule_name, hit_count in title_result.matched_rules.items():
            counts[rule_name] = counts.get(rule_name, 0) + hit_count

        redacted_messages: list[NormalizedMessage] = []
        for msg in conversation.messages:
            msg_result = self.redact_text(msg.content)
            for rule_name, hit_count in msg_result.matched_rules.items():
                counts[rule_name] = counts.get(rule_name, 0) + hit_count

            if msg_result.was_redacted:
                redacted_messages.append(
                    msg.model_copy(
                        update={
                            "content": msg_result.text,
                            "content_hash": compute_message_hash(msg.role, msg_result.text),
                        }
                    )
                )
            else:
                redacted_messages.append(msg)

        if not counts:
            return conversation, counts

        new_hash = compute_conversation_hash(title_result.text, redacted_messages)
        redacted_conv = conversation.model_copy(
            update={
                "title": title_result.text,
                "messages": redacted_messages,
                "content_hash": new_hash,
            }
        )
        return redacted_conv, counts
