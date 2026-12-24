"""Unit tests for token-aware chronological conversation chunking."""

from pkm.domain.enums import MessageRole
from pkm.normalization import RawMessageInput, normalize_conversation
from pkm.processing import ChunkingConfig, ConversationChunker, estimate_tokens


def test_chunker_returns_empty_for_empty_conversation() -> None:
    """Empty conversations yield zero chunks."""
    conv = normalize_conversation(title="Empty", messages=[])
    assert ConversationChunker().chunk(conv) == []


def test_chunker_returns_single_chunk_when_within_budget() -> None:
    """Short conversations remain a single chunk with no carry-forward context."""
    conv = normalize_conversation(
        title="Short Topic",
        messages=[
            RawMessageInput(role=MessageRole.USER, content="What is WAL mode in SQLite?"),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content="Write-Ahead Logging allows concurrent readers alongside one writer.",
            ),
        ],
    )
    chunks = ConversationChunker().chunk(conv)

    assert len(chunks) == 1
    assert chunks[0].chunk_index == 0
    assert chunks[0].total_chunks == 1
    assert chunks[0].start_sequence == 0
    assert chunks[0].end_sequence == 1
    assert chunks[0].carry_forward_context is None
    assert chunks[0].estimated_tokens > 0
    assert len(chunks[0].chunk_hash) == 64


def test_chunker_splits_multi_message_conversation_with_carry_forward() -> None:
    """Long multi-message chats split cleanly on message boundaries with carry-forward."""
    messages = [
        RawMessageInput(
            role=MessageRole.USER if idx % 2 == 0 else MessageRole.ASSISTANT,
            content=f"Message {idx}: " + ("concept detail " * 30),
            source_message_id=f"m-{idx}",
        )
        for idx in range(8)
    ]
    conv = normalize_conversation(title="Long Architecture Review", messages=messages)
    config = ChunkingConfig(max_chunk_tokens=300, carry_forward_max_chars=160)
    chunks = ConversationChunker(config).chunk(conv)

    assert len(chunks) > 2
    assert all(c.total_chunks == len(chunks) for c in chunks)
    assert all(c.estimated_tokens <= config.max_chunk_tokens for c in chunks)
    assert chunks[0].carry_forward_context is None
    for idx in range(1, len(chunks)):
        assert chunks[idx].carry_forward_context is not None
        assert len(chunks[idx].carry_forward_context or "") <= 160
        assert chunks[idx].start_sequence >= chunks[idx - 1].end_sequence

    reconstructed_ids = [m.source_message_id for c in chunks for m in c.messages]
    assert reconstructed_ids == [f"m-{idx}" for idx in range(8)]
    assert chunks == ConversationChunker(config).chunk(conv)


def test_chunker_splits_oversized_message_preserving_code_fence_blocks() -> None:
    """Oversized single messages split between paragraphs and keep code blocks valid."""
    big_code = "```python\n" + "\n".join(f"line_{i} = {i} * 2" for i in range(120)) + "\n```"
    content = (
        "Intro paragraph explaining the background.\n\n"
        + big_code
        + "\n\nClosing summary paragraph with key takeaway."
    )
    conv = normalize_conversation(
        title="Remote Access Topics",
        messages=[
            RawMessageInput(role=MessageRole.USER, content="Show example", source_message_id="u1"),
            RawMessageInput(role=MessageRole.ASSISTANT, content=content, source_message_id="a1"),
        ],
    )
    config = ChunkingConfig(max_chunk_tokens=250, carry_forward_max_chars=120)
    chunks = ConversationChunker(config).chunk(conv)

    assert len(chunks) >= 3
    assistant_parts = [m for c in chunks for m in c.messages if m.role == MessageRole.ASSISTANT]
    assert len(assistant_parts) >= 2
    assert all(part.sequence_number == 1 for part in assistant_parts)
    assert all(part.source_message_id == "a1" for part in assistant_parts)

    # Every chunk containing fenced code must have balanced opening/closing fence markers.
    for part in assistant_parts:
        fence_count = sum(1 for line in part.content.splitlines() if line.startswith("```"))
        assert fence_count % 2 == 0, f"Unbalanced fence in chunk part:\n{part.content}"

    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2
