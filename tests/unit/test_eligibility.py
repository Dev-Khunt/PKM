"""Unit tests for deterministic conversation eligibility filtering."""

from pkm.domain.enums import MessageRole, ProcessingStatus
from pkm.normalization import RawMessageInput, normalize_conversation
from pkm.processing import EligibilityConfig, EligibilityFilter


def _make_conv(title: str, pairs: list[tuple[MessageRole, str]]) -> object:
    return normalize_conversation(
        title=title,
        messages=[RawMessageInput(role=role, content=text) for role, text in pairs],
    )


def test_eligibility_accepts_meaningful_conversations_across_domains() -> None:
    """Substantive chats (technical, finance, health) pass eligibility checks."""
    filt = EligibilityFilter()
    conv = normalize_conversation(
        title="Index Fund Allocation",
        messages=[
            RawMessageInput(
                role=MessageRole.USER,
                content="How should I think about rebalancing index funds annually?",
            ),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content=(
                    "Rebalancing restores your target asset allocation by trimming assets "
                    "that outperformed and adding to laggards, which manages drift risk."
                ),
            ),
        ],
    )
    decision = filt.evaluate(conv)

    assert decision.is_eligible is True
    assert decision.status == ProcessingStatus.PENDING
    assert decision.stats["user_messages"] == 1
    assert decision.stats["assistant_messages"] == 1


def test_eligibility_skips_excluded_keyword_without_leaking_text() -> None:
    """Configured exclusion keywords match title or messages case-insensitively."""
    filt = EligibilityFilter(
        EligibilityConfig(exclusion_keywords=("medical record", "salary slip"))
    )
    conv = normalize_conversation(
        title="Personal Salary Slip Review",
        messages=[
            RawMessageInput(role=MessageRole.USER, content="Can you summarize this breakdown?"),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content=(
                    "Here is a detailed breakdown of deductions, tax withholdings, and "
                    "net pay components across each line item in the document."
                ),
            ),
        ],
    )
    decision = filt.evaluate(conv)

    assert decision.is_eligible is False
    assert decision.status == ProcessingStatus.SKIPPED_EXCLUDED
    assert "salary slip" not in decision.reason.lower()


def test_eligibility_skips_empty_unanswered_and_short_chats() -> None:
    """Chats missing turns or below character thresholds are marked SKIPPED_LOW_VALUE."""
    filt = EligibilityFilter()

    empty_conv = normalize_conversation(title="Empty", messages=[])
    assert filt.evaluate(empty_conv).status == ProcessingStatus.SKIPPED_LOW_VALUE

    unanswered = normalize_conversation(
        title="One-sided",
        messages=[
            RawMessageInput(role=MessageRole.USER, content="A" * 200),
            RawMessageInput(role=MessageRole.USER, content="B" * 200),
        ],
    )
    assert filt.evaluate(unanswered).status == ProcessingStatus.SKIPPED_LOW_VALUE

    too_short = normalize_conversation(
        title="Brief",
        messages=[
            RawMessageInput(role=MessageRole.USER, content="Status?"),
            RawMessageInput(role=MessageRole.ASSISTANT, content="All systems are running."),
        ],
    )
    assert filt.evaluate(too_short).status == ProcessingStatus.SKIPPED_LOW_VALUE


def test_eligibility_skips_greetings_only() -> None:
    """Conversations whose user turns are exclusively greetings/acknowledgements skip AI."""
    filt = EligibilityFilter()
    conv = normalize_conversation(
        title="Chat",
        messages=[
            RawMessageInput(role=MessageRole.USER, content="Hello!"),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content=(
                    "Hi there! How can I help you today? Feel free to ask about coding, "
                    "writing, planning, or any topic you want to explore."
                ),
            ),
            RawMessageInput(role=MessageRole.USER, content="Thanks!"),
        ],
    )
    decision = filt.evaluate(conv)

    assert decision.is_eligible is False
    assert decision.status == ProcessingStatus.SKIPPED_LOW_VALUE
    assert "greetings" in decision.reason.lower()


def test_eligibility_skips_mechanical_one_off_but_keeps_explanatory_ones() -> None:
    """Short one-off formatting skips AI, while explanatory follow-ups stay eligible."""
    filt = EligibilityFilter()

    mechanical = normalize_conversation(
        title="Grammar fix",
        messages=[
            RawMessageInput(
                role=MessageRole.USER,
                content="Please fix the grammar: me and him goes to market yesterday evening.",
            ),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content=(
                    "Corrected version: He and I went to the market yesterday evening. "
                    "Let me know if you need another revision."
                ),
            ),
        ],
    )
    assert filt.evaluate(mechanical).status == ProcessingStatus.SKIPPED_LOW_VALUE

    explanatory = normalize_conversation(
        title="Grammar rule",
        messages=[
            RawMessageInput(
                role=MessageRole.USER,
                content="Fix the grammar and explain why 'he and I' is used here instead of 'me'.",
            ),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content=(
                    "He and I went to the market. Subject pronouns ('he', 'I') are used "
                    "because they perform the action of the verb 'went'."
                ),
            ),
        ],
    )
    assert filt.evaluate(explanatory).is_eligible is True
