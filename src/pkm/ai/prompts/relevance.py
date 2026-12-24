"""Versioned lightweight AI relevance classification prompt and schema."""

from pydantic import BaseModel, ConfigDict, Field

from pkm.domain.models import NormalizedConversation

RELEVANCE_PROMPT_VERSION = "relevance_v1"


class RelevanceAssessment(BaseModel):
    """Structured relevance classification for ambiguous conversations."""

    model_config = ConfigDict(frozen=True)

    is_relevant: bool
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    reason: str = Field(min_length=1)


def build_relevance_system_prompt() -> str:
    """Return the versioned system prompt for lightweight relevance classification."""
    return (
        f"You are a PKM relevance classifier (prompt_version={RELEVANCE_PROMPT_VERSION}).\n"
        "Decide whether a conversation contains durable knowledge worth saving in a personal "
        "knowledge base (concepts, procedures, problem solutions, decisions, comparisons, "
        "references, career/finance/health insights, or project notes).\n"
        "Reject trivial chitchat, pure greetings, or one-off mechanical edits with no "
        "reusable learning. Return valid JSON matching the schema."
    )


def build_relevance_user_prompt(
    conversation: NormalizedConversation, *, max_preview_chars: int = 2_000
) -> str:
    """Format a compact conversation preview for relevance classification."""
    parts = [f"Title: {conversation.title}", "Preview:"]
    remaining = max_preview_chars
    for msg in conversation.messages:
        if remaining <= 0:
            break
        snippet = msg.content[:remaining]
        parts.append(f"[{msg.role.value}] {snippet}")
        remaining -= len(snippet)
    return "\n\n".join(parts)
