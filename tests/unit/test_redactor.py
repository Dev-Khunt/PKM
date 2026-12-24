"""Unit tests for deterministic pre-AI secret and sensitive data redaction."""

import pytest

from pkm.domain.enums import MessageRole
from pkm.normalization import RawMessageInput, SecretRedactor, normalize_conversation


@pytest.mark.parametrize(
    ("secret", "expected_rule", "expected_marker"),
    [
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA123\n-----END RSA PRIVATE KEY-----",
            "private_key_block",
            "[REDACTED:PRIVATE_KEY]",
        ),
        (
            "postgresql://admin:s3cr3tPass!@db.internal:5432/pkm",
            "database_uri_password",
            "postgresql://admin:[REDACTED:DB_PASSWORD]@db.internal:5432/pkm",
        ),
        (
            "mongodb+srv://appuser:supersecret@cluster0.example.net/db",
            "database_uri_password",
            "mongodb+srv://appuser:[REDACTED:DB_PASSWORD]@cluster0.example.net/db",
        ),
        (
            "redis://default:redisPass99@localhost:6379/0",
            "database_uri_password",
            "redis://default:[REDACTED:DB_PASSWORD]@localhost:6379/0",
        ),
        (
            "sk-ant-api03-abcdefghijklmnopqrstuvwxyz123456",
            "anthropic_api_key",
            "[REDACTED:ANTHROPIC_KEY]",
        ),
        (
            "sk-or-v1-abcdefghijklmnopqrstuvwxyz1234567890",
            "openrouter_api_key",
            "[REDACTED:OPENROUTER_KEY]",
        ),
        (
            "sk-proj-abcdefghijklmnopqrstuvwxyz123456",
            "openai_api_key",
            "[REDACTED:OPENAI_KEY]",
        ),
        (
            "gsk_abcdefghijklmnopqrstuvwxyz1234567890",
            "groq_api_key",
            "[REDACTED:GROQ_KEY]",
        ),
        (
            "ghp_abcdefghijklmnopqrstuvwxyz1234567890",
            "github_token",
            "[REDACTED:GITHUB_TOKEN]",
        ),
        (
            "github_pat_11AAAAAA00000000000000_abcdefghijklmnopqrstuvwxyz",
            "github_token",
            "[REDACTED:GITHUB_TOKEN]",
        ),
        (
            "AIzaSyD-1234567890abcdefghijklmnopqrstuvwx",
            "google_api_key",
            "[REDACTED:GOOGLE_API_KEY]",
        ),
        (
            "xoxb-1234567890-1234567890-abcdefghijklmnop",
            "slack_token",
            "[REDACTED:SLACK_TOKEN]",
        ),
        (
            "AKIAIOSFODNN7EXAMPLE",
            "aws_access_key",
            "[REDACTED:AWS_ACCESS_KEY]",
        ),
        (
            "hf_abcdefghijklmnopqrstuvwxyz123456",
            "huggingface_token",
            "[REDACTED:HF_TOKEN]",
        ),
        (
            "sk_live_abcdefghijklmnopqrstuvwxyz1234",
            "stripe_key",
            "[REDACTED:STRIPE_KEY]",
        ),
        (
            "Authorization: Basic dXNlcjpzdXBlcnNlY3JldHBhc3M=",
            "basic_auth_header",
            "Authorization: Basic [REDACTED:BASIC_AUTH]",
        ),
        (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "jwt_token",
            "[REDACTED:JWT]",
        ),
        (
            "Authorization: Bearer abcdef1234567890.xyz_token",
            "bearer_token",
            "Authorization: Bearer [REDACTED:BEARER_TOKEN]",
        ),
        (
            'password = "MyRealPassword987!"',
            "generic_secret_assignment",
            'password = "[REDACTED:SECRET]"',
        ),
        (
            "api_key: prod_live_987654321",
            "generic_secret_assignment",
            "api_key: [REDACTED:SECRET]",
        ),
    ],
)
def test_redactor_masks_all_builtin_secret_types(
    secret: str, expected_rule: str, expected_marker: str
) -> None:
    """Every built-in secret rule masks its target and records its rule count."""
    redactor = SecretRedactor()
    result = redactor.redact_text(f"Config snippet: {secret} end")

    assert result.was_redacted is True
    assert result.redaction_count >= 1
    assert expected_rule in result.matched_rules
    assert expected_marker in result.text
    assert secret not in result.text


def test_redactor_preserves_placeholders_and_normal_technical_text() -> None:
    """Documentation placeholders and plain URLs must not trigger false positives."""
    redactor = SecretRedactor()
    sample = (
        'api_key = "your_api_key_here"\n'
        'password = "<DB_PASSWORD>"\n'
        "secret_key = ${APP_SECRET}\n"
        "Use Bearer authentication for REST APIs.\n"
        "Docs: https://example.com/docs/sqlite-wal"
    )
    result = redactor.redact_text(sample)

    assert result.was_redacted is False
    assert result.redaction_count == 0
    assert result.matched_rules == {}
    assert result.text == sample


def test_redactor_supports_custom_patterns_with_commas_and_literals() -> None:
    """Custom regex quantifiers containing commas and escaped literals are masked."""
    redactor = SecretRedactor(
        extra_patterns=(r"\bACME-[0-9]{4,8}\b",),
        extra_literals=("Project Nightingale",),
    )
    result = redactor.redact_text("Ticket ACME-123456 for project nightingale.")

    assert result.was_redacted is True
    assert result.redaction_count == 2
    assert "ACME-123456" not in result.text
    assert "nightingale" not in result.text.lower()
    assert result.text == "Ticket [REDACTED:SENSITIVE] for [REDACTED:SENSITIVE]."


def test_redactor_rejects_invalid_custom_regex() -> None:
    """Invalid custom regex fails fast with ValueError."""
    with pytest.raises(ValueError, match="Invalid redaction regex"):
        SecretRedactor(extra_patterns=("[unclosed",))


def test_redact_conversation_is_immutable_and_aggregates_counts() -> None:
    """redact_conversation leaves the original untouched and updates redacted hashes."""
    original = normalize_conversation(
        title="Rotate key gsk_abcdefghijklmnopqrstuvwxyz1234567890",
        messages=[
            RawMessageInput(
                role=MessageRole.USER,
                content="My token is ghp_abcdefghijklmnopqrstuvwxyz1234567890",
            ),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content="Revoke that token immediately.",
            ),
        ],
    )
    redactor = SecretRedactor()
    redacted, counts = redactor.redact_conversation(original)

    assert "gsk_" in original.title
    assert "ghp_" in original.messages[0].content
    assert "gsk_" not in redacted.title
    assert "ghp_" not in redacted.messages[0].content
    assert redacted.messages[1] == original.messages[1]
    assert redacted.content_hash != original.content_hash
    assert counts == {"groq_api_key": 1, "github_token": 1}
