"""Content normalization preserving markdown code blocks, indentation, and tables."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from pkm.domain.enums import MessageRole
from pkm.domain.models import NormalizedConversation, NormalizedMessage
from pkm.normalization.hashing import compute_conversation_hash, compute_message_hash

_ZERO_WIDTH_RE = re.compile(r"[\ufeff\u200b\u200c\u200d]")
_OPEN_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+")


@dataclass(frozen=True, slots=True)
class RawMessageInput:
    """Lightweight input adapter allowing normalization of ORM or collector messages."""

    role: MessageRole
    content: str
    sequence_number: int | None = None
    source_message_id: str | None = None
    message_id: str | None = None
    source_timestamp: datetime | None = None


def _is_closing_fence(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.lstrip(" \t")
    if not stripped:
        return False
    count = 0
    for ch in stripped:
        if ch == fence_char:
            count += 1
        else:
            break
    if count < fence_len:
        return False
    return stripped[count:].strip(" \t") == ""


def normalize_title(title: str, *, fallback: str = "Untitled Conversation") -> str:
    """Strip invisible characters and collapse whitespace in a conversation title."""
    cleaned = _ZERO_WIDTH_RE.sub("", title)
    collapsed = " ".join(cleaned.split())
    return collapsed or fallback


def normalize_text(text: str) -> str:
    """Normalize line endings and outer whitespace while preserving code blocks and tables."""
    if not text:
        return ""

    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = unified.split("\n")

    output: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    pending_blank = False

    for line in lines:
        if fence_char is not None:
            output.append(line)
            if _is_closing_fence(line, fence_char, fence_len):
                fence_char = None
                fence_len = 0
            continue

        cleaned_line = _ZERO_WIDTH_RE.sub("", line).rstrip(" \t")
        if cleaned_line == "":
            if output:
                pending_blank = True
            continue

        if pending_blank:
            output.append("")
            pending_blank = False

        fence_match = _OPEN_FENCE_RE.match(cleaned_line)
        if fence_match is not None:
            marker = fence_match.group(1)
            fence_char = marker[0]
            fence_len = len(marker)

        output.append(cleaned_line)

    while output and output[-1] == "":
        output.pop()

    if not output:
        return ""

    first = output[0]
    leading_spaces = len(first) - len(first.lstrip(" "))
    has_indented_code_prefix = first.startswith("\t") or leading_spaces >= 4
    if (
        leading_spaces > 0
        and not has_indented_code_prefix
        and _OPEN_FENCE_RE.match(first) is None
        and _LIST_ITEM_RE.match(first) is None
    ):
        output[0] = first.lstrip(" ")

    return "\n".join(output)


def normalize_conversation(
    *,
    title: str,
    messages: Sequence[RawMessageInput],
    conversation_id: str | None = None,
    source_conversation_id: str | None = None,
    account_key: str | None = None,
    source_url: str | None = None,
    fallback_title: str = "Untitled Conversation",
) -> NormalizedConversation:
    """Normalize a conversation's title and messages, dropping empty entries and hashing."""
    normalized_title = normalize_title(title, fallback=fallback_title)
    normalized_messages: list[NormalizedMessage] = []

    for msg in messages:
        content = normalize_text(msg.content)
        if not content:
            continue
        seq = len(normalized_messages)
        normalized_messages.append(
            NormalizedMessage(
                sequence_number=seq,
                role=msg.role,
                content=content,
                content_hash=compute_message_hash(msg.role, content),
                source_message_id=msg.source_message_id,
                message_id=msg.message_id,
                source_timestamp=msg.source_timestamp,
            )
        )

    content_hash = compute_conversation_hash(normalized_title, normalized_messages)
    return NormalizedConversation(
        title=normalized_title,
        messages=normalized_messages,
        content_hash=content_hash,
        conversation_id=conversation_id,
        source_conversation_id=source_conversation_id,
        account_key=account_key,
        source_url=source_url,
    )
