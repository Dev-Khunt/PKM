"""Shared immutable domain models decoupling normalization and processing layers."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from pkm.domain.enums import MessageRole


class NormalizedMessage(BaseModel):
    """Canonical normalized representation of a single conversation message."""

    model_config = ConfigDict(frozen=True)

    sequence_number: int = Field(ge=0)
    role: MessageRole
    content: str
    content_hash: str
    source_message_id: str | None = None
    message_id: str | None = None
    source_timestamp: datetime | None = None


class NormalizedConversation(BaseModel):
    """Canonical normalized representation of a conversation and its ordered messages."""

    model_config = ConfigDict(frozen=True)

    title: str
    messages: list[NormalizedMessage]
    content_hash: str
    conversation_id: str | None = None
    source_conversation_id: str | None = None
    account_key: str | None = None
    source_url: str | None = None
