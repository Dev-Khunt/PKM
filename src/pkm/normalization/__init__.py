"""Normalization, canonical hashing, and pre-AI secret redaction utilities."""

from pkm.normalization.content_normalizer import (
    RawMessageInput,
    normalize_conversation,
    normalize_text,
    normalize_title,
)
from pkm.normalization.hashing import (
    HashableMessage,
    compute_conversation_hash,
    compute_message_hash,
    compute_text_fingerprint,
    sha256_text,
)
from pkm.normalization.redactor import RedactionResult, RedactionRule, SecretRedactor

__all__ = [
    "HashableMessage",
    "RawMessageInput",
    "RedactionResult",
    "RedactionRule",
    "SecretRedactor",
    "compute_conversation_hash",
    "compute_message_hash",
    "compute_text_fingerprint",
    "normalize_conversation",
    "normalize_text",
    "normalize_title",
    "sha256_text",
]
