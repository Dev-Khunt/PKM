"""Deterministic SHA-256 hashing helpers for messages, conversations, and fingerprints."""

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Protocol

from pkm.domain.enums import MessageRole

_NON_WORD_SPACE_RE = re.compile(r"[^\w\s]")


class HashableMessage(Protocol):
    """Structural protocol for messages included in a conversation hash."""

    @property
    def role(self) -> MessageRole: ...

    @property
    def content(self) -> str: ...

    @property
    def sequence_number(self) -> int: ...


def sha256_text(text: str) -> str:
    """Return a lowercase SHA-256 hex digest for UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_message_hash(role: MessageRole | str, content: str) -> str:
    """Compute the canonical SHA-256 hash stored for a single message."""
    role_value = role.value if isinstance(role, MessageRole) else str(role)
    return sha256_text(f"{role_value}:{content}")


def compute_conversation_hash(title: str, messages: Sequence[HashableMessage]) -> str:
    """Compute a deterministic hash over conversation title and ordered messages."""
    payload = {
        "title": title.strip(),
        "messages": [
            {
                "role": msg.role.value,
                "content": msg.content,
                "sequence_number": msg.sequence_number,
            }
            for msg in messages
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return sha256_text(encoded)


def compute_text_fingerprint(text: str) -> str:
    """Compute a case- and punctuation-insensitive SHA-256 fingerprint for matching."""
    cleaned = _NON_WORD_SPACE_RE.sub(" ", text.lower())
    collapsed = " ".join(cleaned.split())
    return sha256_text(collapsed)
