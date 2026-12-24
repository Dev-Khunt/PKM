"""Structured, secret-safe logging setup."""

import logging
import re
import sys
from datetime import UTC, datetime

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
            r"[\s\S]*?"
            r"-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED]",
    ),
    (
        re.compile(
            r"\b(postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|"
            r"redis|rediss|amqp|amqps|mssql)://([^:\s/@]+):([^@\s/]+)@"
        ),
        r"\1://\2:[REDACTED]@",
    ),
    (re.compile(r"\bgsk_[A-Za-z0-9]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-(?:or-v1-|ant-|proj-|svcacct-|admin-)?[A-Za-z0-9_-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bhf_[A-Za-z0-9]{16,}\b"), "[REDACTED]"),
    (
        re.compile(r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"),
        "[REDACTED]",
    ),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED]",
    ),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(Basic\s+)[A-Za-z0-9+/=]{12,}"), r"\1[REDACTED]"),
)


def mask_secrets(text: str) -> str:
    """Redact API keys, tokens, DB passwords, private keys, and auth headers from text."""
    if not text:
        return text
    masked = text
    for pattern, replacement in _SECRET_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


class SecretMaskingFilter(logging.Filter):
    """Logging filter that scrubs known secret patterns from log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        scrubbed = mask_secrets(message)
        if scrubbed != message:
            record.msg = scrubbed
            record.args = ()
        return True


class UtcFormatter(logging.Formatter):
    """Log formatter emitting UTC ISO-8601 timestamps and scrubbing tracebacks."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=UTC)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    def format(self, record: logging.LogRecord) -> str:
        # Scrub full formatted record including formatted exception tracebacks (`exc_info`).
        return mask_secrets(super().format(record))


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging with UTC timestamps, secret masking, and quiet HTTP transport."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(numeric_level)
    handler.setFormatter(
        UtcFormatter(fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    )
    handler.addFilter(SecretMaskingFilter())

    root_logger = logging.getLogger()
    preserved = [h for h in root_logger.handlers if type(h).__name__ == "LogCaptureHandler"]
    root_logger.handlers.clear()
    for existing in preserved:
        root_logger.addHandler(existing)
    root_logger.setLevel(numeric_level)
    root_logger.addHandler(handler)

    # Prevent verbose HTTP/auth client logs from emitting headers or request details at DEBUG.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("google.auth").setLevel(logging.WARNING)
