"""Platform-agnostic collector interfaces and data transfer models."""

import json
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from pkm.config.settings import AccountConfig
from pkm.domain.enums import CollectionStatus, MessageRole
from pkm.normalization.hashing import compute_conversation_hash, sha256_text

__all__ = [
    "AccountCollectionResult",
    "CollectedConversation",
    "CollectedMessage",
    "Collector",
    "StoredConversationAnchor",
    "StoredMessageAnchor",
    "build_raw_payload",
    "compute_conversation_hash",
    "sha256_text",
]


def build_raw_payload(
    *,
    source_conversation_id: str | None,
    source_url: str | None,
    title: str,
    messages: list["CollectedMessage"],
) -> str:
    """Serialize conversation metadata and ordered messages as JSON for raw storage."""
    return json.dumps(
        {
            "source_conversation_id": source_conversation_id,
            "source_url": source_url,
            "title": title,
            "messages": [msg.model_dump(mode="json") for msg in messages],
        },
        ensure_ascii=False,
    )


class StoredMessageAnchor(BaseModel):
    """Lightweight fingerprint of a persisted message used to stop incremental scrolling."""

    sequence_number: int
    role: MessageRole
    content_hash: str
    source_message_id: str | None = None


class StoredConversationAnchor(BaseModel):
    """Tail checkpoint of a persisted conversation for bottom-up incremental collection."""

    source_conversation_id: str
    title: str
    content_hash: str
    message_count: int
    tail_messages: list[StoredMessageAnchor] = Field(default_factory=list)


class CollectedMessage(BaseModel):
    """Normalized message extracted by a platform collector."""

    role: MessageRole
    content: str
    sequence_number: int
    source_message_id: str | None = None
    source_timestamp: datetime | None = None
    content_hash: str


class CollectedConversation(BaseModel):
    """Normalized conversation extracted by a platform collector."""

    source_conversation_id: str | None = None
    title: str
    source_url: str | None = None
    source_created_at: datetime | None = None
    source_updated_at: datetime | None = None
    messages: list[CollectedMessage] = Field(default_factory=list)
    raw_payload: str | None = None
    content_hash: str
    is_incremental: bool = False
    matched_prefix_count: int | None = None


class AccountCollectionResult(BaseModel):
    """Outcome of collecting conversations for one configured account."""

    account_key: str
    status: CollectionStatus
    conversations: list[CollectedConversation] = Field(default_factory=list)
    error_message: str | None = None
    diagnostic_path: Path | None = None


class Collector(ABC):
    """Abstract interface implemented by platform collectors (ChatGPT, future Gemini)."""

    @abstractmethod
    def authenticate(self, account: AccountConfig) -> None:
        """Open an interactive headed browser session for manual authentication."""
        raise NotImplementedError

    @abstractmethod
    def collect_recent(
        self,
        account: AccountConfig,
        *,
        top_n: int,
        known_conversations: Mapping[str, StoredConversationAnchor] | None = None,
    ) -> AccountCollectionResult:
        """Collect up to `top_n` most recently active conversations for `account`."""
        raise NotImplementedError

