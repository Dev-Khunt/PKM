"""Unit tests for content normalization, canonical hashing, and conversation building."""

from pkm.collectors.base import (
    CollectedMessage,
)
from pkm.collectors.base import (
    compute_conversation_hash as collector_compute_conversation_hash,
)
from pkm.collectors.base import (
    sha256_text as collector_sha256_text,
)
from pkm.domain.enums import MessageRole
from pkm.normalization import (
    RawMessageInput,
    compute_conversation_hash,
    compute_message_hash,
    compute_text_fingerprint,
    normalize_conversation,
    normalize_text,
    normalize_title,
    sha256_text,
)


def test_normalize_text_cleans_line_endings_and_outer_whitespace() -> None:
    """CRLF/CR, zero-width chars, outer whitespace, and extra blank lines are normalized."""
    raw = "\r\n  \ufeffHello\u200b world   \r\n\r\n\r\n\r\nSecond paragraph.\t  \r\n\n"
    assert normalize_text(raw) == "Hello world\n\nSecond paragraph."


def test_normalize_text_preserves_fenced_code_blocks_and_tables() -> None:
    """Fenced code blocks (``` and ~~~), indentation, tables, and nested lists stay intact."""
    raw = (
        "Summary:   \n\n\n"
        "```python\n"
        "def greet(name):\n"
        "    if name:   \n"
        "\n\n"
        "        return f'hi {name}'\n"
        "```\n\n\n"
        "~~~yaml\n"
        "items:\n"
        "  - one\n"
        "  - two\n"
        "~~~\n\n"
        "| Key | Value |\n"
        "| --- | ----- |\n"
        "| WAL | ON    |\n\n"
        "- Parent\n"
        "  - Child\n"
    )
    expected = (
        "Summary:\n\n"
        "```python\n"
        "def greet(name):\n"
        "    if name:   \n"
        "\n\n"
        "        return f'hi {name}'\n"
        "```\n\n"
        "~~~yaml\n"
        "items:\n"
        "  - one\n"
        "  - two\n"
        "~~~\n\n"
        "| Key | Value |\n"
        "| --- | ----- |\n"
        "| WAL | ON    |\n\n"
        "- Parent\n"
        "  - Child"
    )
    assert normalize_text(raw) == expected


def test_normalize_text_preserves_indented_code_and_handles_empty() -> None:
    """Four-space indented code and empty inputs are handled safely."""
    assert normalize_text("") == ""
    assert normalize_text("   \n\t\r\n  ") == ""
    indented = "    x = 1\n    y = 2\n"
    assert normalize_text(indented) == "    x = 1\n    y = 2"


def test_normalize_title_collapses_whitespace_and_uses_fallback() -> None:
    """Titles strip invisible characters, collapse whitespace, and fall back when blank."""
    assert normalize_title("  \ufeffSQLite\u200b\n   WAL   Mode  ") == "SQLite WAL Mode"
    assert normalize_title("   \u200b\n  ", fallback="Default Title") == "Default Title"


def test_hashing_matches_collector_reexports_and_fingerprints_ignore_punctuation() -> None:
    """Canonical hash helpers stay 100% consistent with Phase 2 collector exports."""
    assert sha256_text("hello") == collector_sha256_text("hello")
    assert compute_message_hash(MessageRole.USER, "hello") == sha256_text("user:hello")

    msg = CollectedMessage(
        role=MessageRole.USER,
        content="Explain WAL",
        sequence_number=0,
        content_hash=compute_message_hash(MessageRole.USER, "Explain WAL"),
    )
    assert compute_conversation_hash("SQLite", [msg]) == collector_compute_conversation_hash(
        "SQLite", [msg]
    )

    assert compute_text_fingerprint("Auth vs. AuthZ!!") == compute_text_fingerprint(
        "  auth   vs   authz "
    )
    assert compute_text_fingerprint("Auth vs AuthZ") != compute_text_fingerprint("REST vs GraphQL")


def test_normalize_conversation_drops_empty_messages_and_reindexes() -> None:
    """Empty/whitespace messages are dropped and sequence numbers become contiguous."""
    conv = normalize_conversation(
        title="  SQLite\n  Guide ",
        source_conversation_id="conv-1",
        account_key="account_a",
        messages=[
            RawMessageInput(role=MessageRole.USER, content="  \u200b\r\n "),
            RawMessageInput(
                role=MessageRole.USER,
                content="  How does WAL work?  ",
                source_message_id="u1",
                message_id="msg-1",
            ),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content="Readers do not block writers.\r\n\r\n\r\nCheckpoints flush WAL.",
                source_message_id="a1",
                message_id="msg-2",
            ),
        ],
    )

    assert conv.title == "SQLite Guide"
    assert conv.source_conversation_id == "conv-1"
    assert conv.account_key == "account_a"
    assert [(m.sequence_number, m.role, m.source_message_id) for m in conv.messages] == [
        (0, MessageRole.USER, "u1"),
        (1, MessageRole.ASSISTANT, "a1"),
    ]
    assert conv.messages[1].content == "Readers do not block writers.\n\nCheckpoints flush WAL."
    assert conv.messages[0].content_hash == compute_message_hash(
        MessageRole.USER, "How does WAL work?"
    )
    assert conv.content_hash == compute_conversation_hash(conv.title, conv.messages)
