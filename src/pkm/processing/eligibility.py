"""Deterministic relevance and eligibility filtering prior to AI extraction."""

import re

from pydantic import BaseModel, ConfigDict, Field

from pkm.domain.enums import MessageRole, ProcessingStatus
from pkm.domain.models import NormalizedConversation

_TRIVIAL_MESSAGES: frozenset[str] = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "yo",
        "ok",
        "okay",
        "k",
        "thanks",
        "thank you",
        "thx",
        "ty",
        "cool",
        "nice",
        "great",
        "awesome",
        "got it",
        "understood",
        "sounds good",
        "bye",
        "goodbye",
        "good morning",
        "good afternoon",
        "good evening",
        "good night",
        "test",
        "testing",
        "ping",
    }
)
_PUNCT_STRIP_RE = re.compile(r"[^\w\s]")
_MECHANICAL_DIRECTIVE_RE = re.compile(
    r"^(?:please\s+)?(?:"
    r"translate"
    r"|fix\s+(?:the\s+)?(?:grammar|spelling|typos)"
    r"|proofread"
    r"|rephrase"
    r"|rewrite"
    r"|paraphrase"
    r"|format\s+(?:this\s+)?as\s+json"
    r"|minify"
    r"|prettify"
    r"|convert\s+to\s+(?:uppercase|lowercase)"
    r")\b",
    flags=re.IGNORECASE,
)
_EXPLANATORY_MARKER_RE = re.compile(
    r"\b(?:why|explain|how does|how do|difference between|compare|because|trade-?off|principle)\b",
    flags=re.IGNORECASE,
)
_FENCED_BLOCK_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")


class EligibilityConfig(BaseModel):
    """Configurable thresholds for deterministic conversation eligibility filtering."""

    model_config = ConfigDict(frozen=True)

    min_total_chars: int = Field(default=120, ge=0)
    min_assistant_chars: int = Field(default=80, ge=0)
    min_meaningful_messages: int = Field(default=2, ge=1)
    exclusion_keywords: tuple[str, ...] = ()


class EligibilityDecision(BaseModel):
    """Persisted-ready outcome of deterministic eligibility evaluation."""

    model_config = ConfigDict(frozen=True)

    is_eligible: bool
    status: ProcessingStatus
    reason: str
    stats: dict[str, int]


def _normalize_for_trivial_check(text: str) -> str:
    stripped = _PUNCT_STRIP_RE.sub(" ", text.lower())
    return " ".join(stripped.split())


def _is_mechanical_one_off(user_text: str, assistant_text: str, total_chars: int) -> bool:
    if total_chars > 600:
        return False
    if _MECHANICAL_DIRECTIVE_RE.match(user_text.strip()) is None:
        return False
    if _EXPLANATORY_MARKER_RE.search(user_text) or _EXPLANATORY_MARKER_RE.search(assistant_text):
        return False
    if _FENCED_BLOCK_RE.search(assistant_text):
        prose_only = _FENCED_BLOCK_RE.sub("", assistant_text).strip()
        if len(prose_only) > 250:
            return False
    return True


class EligibilityFilter:
    """Filter out excluded and clearly low-value conversations without calling an AI model."""

    def __init__(self, config: EligibilityConfig | None = None) -> None:
        self._config = config or EligibilityConfig()
        self._exclusion_keywords: tuple[str, ...] = tuple(
            kw.strip().lower() for kw in self._config.exclusion_keywords if kw.strip()
        )

    def _matches_exclusion(self, conversation: NormalizedConversation) -> bool:
        if not self._exclusion_keywords:
            return False
        title_lower = conversation.title.lower()
        if any(keyword in title_lower for keyword in self._exclusion_keywords):
            return True
        for msg in conversation.messages:
            content_lower = msg.content.lower()
            if any(keyword in content_lower for keyword in self._exclusion_keywords):
                return True
        return False

    def evaluate(self, conversation: NormalizedConversation) -> EligibilityDecision:
        """Evaluate whether a normalized conversation should proceed to AI extraction."""
        user_msgs = [m for m in conversation.messages if m.role == MessageRole.USER]
        assistant_msgs = [m for m in conversation.messages if m.role == MessageRole.ASSISTANT]
        total_chars = sum(len(m.content) for m in conversation.messages)
        assistant_chars = sum(len(m.content) for m in assistant_msgs)

        stats: dict[str, int] = {
            "message_count": len(conversation.messages),
            "user_messages": len(user_msgs),
            "assistant_messages": len(assistant_msgs),
            "total_chars": total_chars,
            "assistant_chars": assistant_chars,
        }

        if self._matches_exclusion(conversation):
            return EligibilityDecision(
                is_eligible=False,
                status=ProcessingStatus.SKIPPED_EXCLUDED,
                reason="Matched configured exclusion rule",
                stats=stats,
            )

        if (
            len(conversation.messages) < self._config.min_meaningful_messages
            or not user_msgs
            or not assistant_msgs
        ):
            return EligibilityDecision(
                is_eligible=False,
                status=ProcessingStatus.SKIPPED_LOW_VALUE,
                reason="Insufficient conversation turns",
                stats=stats,
            )

        if (
            total_chars < self._config.min_total_chars
            or assistant_chars < self._config.min_assistant_chars
        ):
            return EligibilityDecision(
                is_eligible=False,
                status=ProcessingStatus.SKIPPED_LOW_VALUE,
                reason="Conversation below minimum length threshold",
                stats=stats,
            )

        if all(
            _normalize_for_trivial_check(m.content) in _TRIVIAL_MESSAGES for m in user_msgs
        ):
            return EligibilityDecision(
                is_eligible=False,
                status=ProcessingStatus.SKIPPED_LOW_VALUE,
                reason="Only greetings or acknowledgements",
                stats=stats,
            )

        if (
            len(user_msgs) == 1
            and len(assistant_msgs) == 1
            and _is_mechanical_one_off(
                user_msgs[0].content, assistant_msgs[0].content, total_chars
            )
        ):
            return EligibilityDecision(
                is_eligible=False,
                status=ProcessingStatus.SKIPPED_LOW_VALUE,
                reason="One-off mechanical formatting or translation request",
                stats=stats,
            )

        return EligibilityDecision(
            is_eligible=True,
            status=ProcessingStatus.PENDING,
            reason="Passed deterministic eligibility checks",
            stats=stats,
        )
