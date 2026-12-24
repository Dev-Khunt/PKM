"""Unit tests for ChatGPT HTML parsing, auth/challenge detection, and profile locks."""

import logging
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.sync_api import Page

from pkm.collectors.base import (
    CollectedMessage,
    StoredConversationAnchor,
    StoredMessageAnchor,
    sha256_text,
)
from pkm.collectors.chatgpt.browser_session import (
    check_profile_not_locked,
    detect_auth_or_challenge,
)
from pkm.collectors.chatgpt.collector import ChatGPTCollector
from pkm.collectors.chatgpt.conversation_list import SidebarChatEntry, parse_sidebar_html
from pkm.collectors.chatgpt.conversation_parser import (
    ConversationSnapshotAccumulator,
    build_incremental_conversation,
    find_anchor_match,
    merge_conversation_snapshots,
    parse_conversation_html,
)
from pkm.domain.enums import MessageRole
from pkm.domain.exceptions import DomExtractionError, ProfileLockedError

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "chatgpt"


def test_parse_sidebar_html_respects_top_n_and_deduplicates() -> None:
    """Sidebar parser deduplicates repeated links and caps at top_n."""
    html = (FIXTURES_DIR / "sidebar.html").read_text(encoding="utf-8")
    entries = parse_sidebar_html(html, base_url="https://chatgpt.com", top_n=5)

    assert len(entries) == 5
    assert [e.source_conversation_id for e in entries] == [
        "chat-001",
        "chat-002",
        "chat-003",
        "chat-004",
        "chat-005",
    ]
    assert entries[0].title == "SQLite WAL Mode Deep Dive"
    assert entries[0].url == "https://chatgpt.com/c/chat-001"


def test_parse_sidebar_html_ignores_configured_ids_backfills_top_n_and_hides_ids_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ignored sidebar chats are skipped before counting top_n and never logged by ID."""
    html = (FIXTURES_DIR / "sidebar.html").read_text(encoding="utf-8")
    with caplog.at_level(logging.INFO, logger="pkm.collectors.chatgpt.conversation_list"):
        entries = parse_sidebar_html(
            html,
            base_url="https://chatgpt.com",
            top_n=3,
            ignore_conversation_ids=[
                "chat-001",
                "https://chatgpt.com/c/CHAT-003?ref=sidebar",
            ],
        )

    assert [e.source_conversation_id for e in entries] == [
        "chat-002",
        "chat-004",
        "chat-005",
    ]
    assert "Skipped 2 ignored sidebar conversation(s)." in caplog.text
    assert "chat-001" not in caplog.text
    assert "chat-003" not in caplog.text
    assert "CHAT-003" not in caplog.text


def test_parse_conversation_html_extracts_messages_and_code_blocks() -> None:
    """Conversation parser extracts ordered roles and preserves fenced code blocks."""
    html = (FIXTURES_DIR / "conversation.html").read_text(encoding="utf-8")
    conv = parse_conversation_html(
        html,
        source_conversation_id="chat-001",
        source_url="https://chatgpt.com/c/chat-001",
    )

    assert conv.title == "SQLite WAL Mode Deep Dive"
    assert conv.source_conversation_id == "chat-001"
    assert len(conv.messages) == 2

    assert conv.messages[0].role == MessageRole.USER
    assert conv.messages[0].sequence_number == 0
    assert conv.messages[0].source_message_id == "msg-u1"
    assert "WAL mode" in conv.messages[0].content

    assert conv.messages[1].role == MessageRole.ASSISTANT
    assert conv.messages[1].sequence_number == 1
    assert "```python\n" in conv.messages[1].content
    assert 'conn.execute("PRAGMA journal_mode=WAL;")' in conv.messages[1].content
    assert conv.raw_payload is not None


def test_parse_conversation_html_raises_when_no_messages() -> None:
    """Empty/unrecognized conversation HTML raises DomExtractionError."""
    with pytest.raises(DomExtractionError):
        parse_conversation_html(
            "<html><head><title>ChatGPT</title></head><body><p>Loading</p></body></html>",
            source_conversation_id="missing",
        )


def test_detect_auth_or_challenge_identifies_turnstile_and_login() -> None:
    """Challenge and login pages are flagged without any bypass attempt."""
    blocked = detect_auth_or_challenge(
        url="https://chatgpt.com/",
        title="Just a moment...",
        html='<div class="cf-turnstile">Verify you are human</div>',
    )
    assert blocked is not None
    assert blocked[0] == "blocked"

    login = detect_auth_or_challenge(
        url="https://chatgpt.com/auth/login",
        title="Log in",
        html="<button>Log in or sign up</button>",
    )
    assert login is not None
    assert login[0] == "auth_required"

    authenticated = detect_auth_or_challenge(
        url="https://chatgpt.com/c/chat-001",
        title="SQLite WAL Mode Deep Dive",
        html=(FIXTURES_DIR / "conversation.html").read_text(encoding="utf-8"),
    )
    assert authenticated is None

    # Passive Cloudflare telemetry script in authenticated pages must not false-positive.
    passive_telemetry = detect_auth_or_challenge(
        url="https://chatgpt.com/",
        title="ChatGPT",
        html=(
            '<html><head><script src="/cdn-cgi/challenge-platform/scripts/jsd/api.js">'
            '</script></head><body><nav aria-label="Chat history"></nav></body></html>'
        ),
    )
    assert passive_telemetry is None


def test_parse_conversation_html_supports_2026_search_unit_dom() -> None:
    """Parser extracts 2026 ChatGPT DOM turns and strips UI buttons, SVGs, and SVG titles."""
    html = """<!DOCTYPE html>
    <html>
    <head><title>Remote Access Topics</title></head>
    <body>
      <div data-chatgpt-search-unit-key="turn1:0:user" data-chatgpt-search-message-ids="u-1">
        <div data-user-message-bubble="true"><p>Explain Tailscale</p></div>
        <div data-markdown-copy="exclude"><button>Copy</button></div>
      </div>
      <div data-chatgpt-assistant-response=""
           data-chatgpt-search-unit-key="turn1:1:assistant"
           data-chatgpt-search-message-ids="a-1 a-1">
        <h4 class="sr-only">ChatGPT said:</h4>
        <p>Tailscale creates a WireGuard mesh VPN.</p>
        <pre><code>tailscale up</code></pre>
        <div data-markdown-copy="exclude">
          <button>Copy</button><svg><title>ChatGPT</title></svg>
        </div>
      </div>
    </body>
    </html>"""
    conv = parse_conversation_html(html, source_conversation_id="conv-2026")

    assert conv.title == "Remote Access Topics"
    assert len(conv.messages) == 2
    assert conv.messages[0].role == MessageRole.USER
    assert conv.messages[0].source_message_id == "u-1"
    assert conv.messages[0].content == "Explain Tailscale"
    assert conv.messages[1].role == MessageRole.ASSISTANT
    assert conv.messages[1].source_message_id == "a-1"
    assert "ChatGPT said:" not in conv.messages[1].content
    assert "Copy" not in conv.messages[1].content
    assert "```" in conv.messages[1].content
    assert "tailscale up" in conv.messages[1].content


def test_merge_conversation_snapshots_preserves_turn_order_across_virtualization() -> None:
    """Virtualized turns hydrated in later scroll snapshots preserve chronological order."""
    snap_top = """<html><head><title>Remote Access</title></head><body>
      <div data-chatgpt-search-unit-key="t1:0:user"><p>Prompt 1</p></div>
      <div data-chatgpt-search-unit-key="t2:0:user"><p>Prompt 2</p></div>
    </body></html>"""
    snap_mid = """<html><head><title>Remote Access</title></head><body>
      <div data-chatgpt-search-unit-key="t1:0:user"><p>Prompt 1</p></div>
      <div data-chatgpt-search-unit-key="t1:1:assistant"><p>Answer 1</p></div>
      <div data-chatgpt-search-unit-key="t2:0:user"><p>Prompt 2</p></div>
      <div data-chatgpt-search-unit-key="t2:1:assistant"><p>Answer 2</p></div>
    </body></html>"""

    conv = merge_conversation_snapshots([snap_top, snap_mid], source_conversation_id="c-virt")
    assert [(m.sequence_number, m.role, m.content) for m in conv.messages] == [
        (0, MessageRole.USER, "Prompt 1"),
        (1, MessageRole.ASSISTANT, "Answer 1"),
        (2, MessageRole.USER, "Prompt 2"),
        (3, MessageRole.ASSISTANT, "Answer 2"),
    ]


def test_check_profile_not_locked_raises_when_singleton_lock_exists(tmp_path: Path) -> None:
    """Existing SingletonLock file fails fast with ProfileLockedError."""
    (tmp_path / "SingletonLock").write_text("1234", encoding="utf-8")
    with pytest.raises(ProfileLockedError):
        check_profile_not_locked(tmp_path)


def _turn_html(
    turns: list[tuple[str, str, str, str | None]], *, title: str = "Ongoing Chat"
) -> str:
    """Build minimal 2026 ChatGPT turn HTML from `(turn_key, role, text, msg_id)` tuples."""
    parts = [f"<html><head><title>{title}</title></head><body>"]
    for turn_key, _role, text, msg_id in turns:
        id_attr = f' data-chatgpt-search-message-ids="{msg_id}"' if msg_id else ""
        parts.append(
            f'<div data-chatgpt-search-unit-key="{turn_key}"{id_attr}><p>{text}</p></div>'
        )
    parts.append("</body></html>")
    return "".join(parts)


def _msg_hash(role: MessageRole, text: str) -> str:
    return sha256_text(f"{role.value}:{text}")


def test_accumulator_bottom_up_handles_overlap_disjoint_and_late_hydration() -> None:
    """Bottom-up accumulator keeps chronological order across overlapping and disjoint steps."""
    acc = ConversationSnapshotAccumulator()
    # Bottom snapshot shows turns 3 and 4.
    acc.add_snapshot(
        _turn_html([("t3:0:user", "user", "Q3", "m3"), ("t4:0:user", "user", "Q4", "m4")]),
        direction="up",
    )
    # Disjoint upper snapshot (jumped past a large middle turn) shows turn 1.
    acc.add_snapshot(
        _turn_html([("t1:0:user", "user", "Q1", "m1")]),
        direction="up",
    )
    # Later snapshot bridges turns 1, 2, and 3 (late-hydrated middle turn).
    acc.add_snapshot(
        _turn_html(
            [
                ("t1:0:user", "user", "Q1", "m1"),
                ("t2:0:user", "user", "Q2", "m2"),
                ("t3:0:user", "user", "Q3", "m3"),
            ]
        ),
        direction="up",
    )

    conv = acc.build_full_conversation(source_conversation_id="c-up")
    assert [(m.sequence_number, m.content) for m in conv.messages] == [
        (0, "Q1"),
        (1, "Q2"),
        (2, "Q3"),
        (3, "Q4"),
    ]


def test_find_anchor_match_uuid_hash_regeneration_and_legacy_no_ids() -> None:
    """Anchor matching handles exact hits, regenerated replies, and ID-less legacy turns."""
    anchor_uuid = StoredConversationAnchor(
        source_conversation_id="c-1",
        title="Ongoing Chat",
        content_hash="hash-v1",
        message_count=4,
        tail_messages=[
            StoredMessageAnchor(
                sequence_number=2,
                role=MessageRole.USER,
                content_hash=_msg_hash(MessageRole.USER, "Q2"),
                source_message_id="u2",
            ),
            StoredMessageAnchor(
                sequence_number=3,
                role=MessageRole.ASSISTANT,
                content_hash=_msg_hash(MessageRole.ASSISTANT, "A2 old"),
                source_message_id="a2",
            ),
        ],
    )

    # Exact unchanged bottom match.
    scraped_same = [
        CollectedMessage(
            role=MessageRole.USER,
            content="Q2",
            sequence_number=0,
            source_message_id="u2",
            content_hash=_msg_hash(MessageRole.USER, "Q2"),
        ),
        CollectedMessage(
            role=MessageRole.ASSISTANT,
            content="A2 old",
            sequence_number=1,
            source_message_id="a2",
            content_hash=_msg_hash(MessageRole.ASSISTANT, "A2 old"),
        ),
    ]
    assert find_anchor_match(scraped_same, anchor_uuid) == (1, 4)

    # New trailing messages appended after anchor.
    scraped_appended = [
        *scraped_same,
        CollectedMessage(
            role=MessageRole.USER,
            content="Q3",
            sequence_number=2,
            source_message_id="u3",
            content_hash=_msg_hash(MessageRole.USER, "Q3"),
        ),
    ]
    assert find_anchor_match(scraped_appended, anchor_uuid) == (1, 4)

    # Same UUID `a2` with regenerated content must NOT match tail[-1]; anchors on tail[-2] (`u2`).
    scraped_regen = [
        scraped_same[0],
        CollectedMessage(
            role=MessageRole.ASSISTANT,
            content="A2 regenerated",
            sequence_number=1,
            source_message_id="a2",
            content_hash=_msg_hash(MessageRole.ASSISTANT, "A2 regenerated"),
        ),
    ]
    assert find_anchor_match(scraped_regen, anchor_uuid) == (0, 3)

    # Missing anchor returns None.
    scraped_other = [
        CollectedMessage(
            role=MessageRole.USER,
            content="Branched",
            sequence_number=0,
            source_message_id="u99",
            content_hash=_msg_hash(MessageRole.USER, "Branched"),
        )
    ]
    assert find_anchor_match(scraped_other, anchor_uuid) is None

    # Unhydrated tail[-1]: UUID `a2` is absent while `u2` and new tail are mounted.
    # Must return None rather than matching `u2` and silently deleting `a2`.
    scraped_unhydrated_tail = [
        scraped_same[0],
        CollectedMessage(
            role=MessageRole.USER,
            content="Q3",
            sequence_number=1,
            source_message_id="u3",
            content_hash=_msg_hash(MessageRole.USER, "Q3"),
        ),
        CollectedMessage(
            role=MessageRole.ASSISTANT,
            content="A3",
            sequence_number=2,
            source_message_id="a3",
            content_hash=_msg_hash(MessageRole.ASSISTANT, "A3"),
        ),
    ]
    assert find_anchor_match(scraped_unhydrated_tail, anchor_uuid) is None

    # Regenerated `a2` visible without `u2` yet must return None so caller scrolls up.
    assert find_anchor_match([scraped_regen[1]], anchor_uuid) is None

    # Legacy DOM (no message IDs): repeated short text "Yes" must NOT false-match alone.
    anchor_legacy = StoredConversationAnchor(
        source_conversation_id="c-leg",
        title="Legacy",
        content_hash="hash-leg",
        message_count=4,
        tail_messages=[
            StoredMessageAnchor(
                sequence_number=2,
                role=MessageRole.USER,
                content_hash=_msg_hash(MessageRole.USER, "Confirm step 2?"),
                source_message_id=None,
            ),
            StoredMessageAnchor(
                sequence_number=3,
                role=MessageRole.ASSISTANT,
                content_hash=_msg_hash(MessageRole.ASSISTANT, "Yes"),
                source_message_id=None,
            ),
        ],
    )
    false_pair = [
        CollectedMessage(
            role=MessageRole.USER,
            content="Confirm step 99?",
            sequence_number=0,
            content_hash=_msg_hash(MessageRole.USER, "Confirm step 99?"),
        ),
        CollectedMessage(
            role=MessageRole.ASSISTANT,
            content="Yes",
            sequence_number=1,
            content_hash=_msg_hash(MessageRole.ASSISTANT, "Yes"),
        ),
    ]
    assert find_anchor_match(false_pair, anchor_legacy) is None

    # Only the tail[-1] text is visible at index 0 -> returns None so caller scrolls up.
    assert find_anchor_match([false_pair[1]], anchor_legacy) is None

    # Exact consecutive 2-message match succeeds.
    true_pair = [
        CollectedMessage(
            role=MessageRole.USER,
            content="Confirm step 2?",
            sequence_number=0,
            content_hash=_msg_hash(MessageRole.USER, "Confirm step 2?"),
        ),
        CollectedMessage(
            role=MessageRole.ASSISTANT,
            content="Yes",
            sequence_number=1,
            content_hash=_msg_hash(MessageRole.ASSISTANT, "Yes"),
        ),
    ]
    assert find_anchor_match(true_pair, anchor_legacy) == (1, 4)


def test_build_incremental_conversation_states() -> None:
    """build_incremental_conversation detects unchanged shortcut, title change, and tail."""
    anchor = StoredConversationAnchor(
        source_conversation_id="c-inc",
        title="Original Title",
        content_hash="orig-hash",
        message_count=2,
        tail_messages=[
            StoredMessageAnchor(
                sequence_number=1,
                role=MessageRole.ASSISTANT,
                content_hash=_msg_hash(MessageRole.ASSISTANT, "A1"),
                source_message_id="a1",
            )
        ],
    )

    acc_same = ConversationSnapshotAccumulator()
    acc_same.add_snapshot(
        _turn_html([("t1:0:assistant", "assistant", "A1", "a1")], title="Original Title"),
        direction="up",
    )
    unchanged = build_incremental_conversation(
        acc_same,
        anchor=anchor,
        matched_idx=0,
        kept_prefix_count=2,
        source_conversation_id="c-inc",
        source_url="https://chatgpt.com/c/c-inc",
        fallback_title="Original Title",
    )
    assert unchanged.is_incremental is True
    assert unchanged.messages == []
    assert unchanged.content_hash == "orig-hash"
    assert unchanged.raw_payload is None

    acc_title = ConversationSnapshotAccumulator()
    acc_title.add_snapshot(
        _turn_html([("t1:0:assistant", "assistant", "A1", "a1")], title="Renamed Title"),
        direction="up",
    )
    renamed = build_incremental_conversation(
        acc_title,
        anchor=anchor,
        matched_idx=0,
        kept_prefix_count=2,
        source_conversation_id="c-inc",
        source_url="https://chatgpt.com/c/c-inc",
        fallback_title="Renamed Title",
    )
    assert renamed.is_incremental is True
    assert renamed.messages == []
    assert renamed.content_hash == ""
    assert renamed.title == "Renamed Title"

    acc_appended = ConversationSnapshotAccumulator()
    acc_appended.add_snapshot(
        _turn_html(
            [
                ("t1:0:assistant", "assistant", "A1", "a1"),
                ("t2:0:user", "user", "Q2", "u2"),
            ],
            title="Original Title",
        ),
        direction="up",
    )
    appended = build_incremental_conversation(
        acc_appended,
        anchor=anchor,
        matched_idx=0,
        kept_prefix_count=2,
        source_conversation_id="c-inc",
        source_url="https://chatgpt.com/c/c-inc",
        fallback_title="Original Title",
    )
    assert appended.is_incremental is True
    assert [m.content for m in appended.messages] == ["Q2"]
    assert appended.matched_prefix_count == 2
    assert appended.content_hash == ""


class _FakeTimelinePage:
    """Minimal Playwright Page stub simulating virtualized vertical scrolling."""

    def __init__(
        self,
        *,
        scroll_height: int,
        client_height: int,
        views: list[tuple[int, int, str]],
    ) -> None:
        self._scroll_height = scroll_height
        self._client_height = client_height
        self._views = views
        self.scroll_top = 0
        self.scroll_calls: list[int] = []
        self.content_calls = 0

    def wait_for_selector(self, selector: str, timeout: int | None = None) -> None:
        return None

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def evaluate(self, script: str, arg: Any = None) -> Any:
        if "scrollHeight" in script:
            return {"scrollHeight": self._scroll_height, "clientHeight": self._client_height}
        max_scroll = max(self._scroll_height - self._client_height, 0)
        self.scroll_top = max(0, min(int(arg), max_scroll))
        self.scroll_calls.append(self.scroll_top)
        return None

    def content(self) -> str:
        self.content_calls += 1
        for low, high, html in self._views:
            if low <= self.scroll_top <= high:
                return html
        return self._views[-1][2]


def test_collector_bottom_up_stops_early_and_falls_back_cleanly() -> None:
    """ChatGPTCollector stops on 1st snapshot when unchanged, early on append, and falls back."""
    collector = ChatGPTCollector()
    entry = SidebarChatEntry(
        source_conversation_id="c-long",
        title="Long Chat",
        url="https://chatgpt.com/c/c-long",
    )
    anchor = StoredConversationAnchor(
        source_conversation_id="c-long",
        title="Long Chat",
        content_hash="h-v1",
        message_count=4,
        tail_messages=[
            StoredMessageAnchor(
                sequence_number=2,
                role=MessageRole.USER,
                content_hash=_msg_hash(MessageRole.USER, "Q2"),
                source_message_id="u2",
            ),
            StoredMessageAnchor(
                sequence_number=3,
                role=MessageRole.ASSISTANT,
                content_hash=_msg_hash(MessageRole.ASSISTANT, "A2"),
                source_message_id="a2",
            ),
        ],
    )

    # 1. Known long unchanged chat: jumps to bottom once, takes 1 snapshot, zero upward scrolls.
    unchanged_page = _FakeTimelinePage(
        scroll_height=2000,
        client_height=800,
        views=[
            (0, 1199, _turn_html([("t1:0:user", "user", "Q1", "u1")], title="Long Chat")),
            (
                1200,
                1200,
                _turn_html(
                    [
                        ("t2:0:user", "user", "Q2", "u2"),
                        ("t2:1:assistant", "assistant", "A2", "a2"),
                    ],
                    title="Long Chat",
                ),
            ),
        ],
    )
    unchanged_conv = collector._collect_conversation(
        cast(Page, unchanged_page), entry=entry, anchor=anchor
    )
    assert unchanged_conv.is_incremental is True
    assert unchanged_conv.messages == []
    assert unchanged_conv.content_hash == "h-v1"
    assert unchanged_page.content_calls == 1
    assert unchanged_page.scroll_calls == [1200]

    # 2. Known long chat with new messages appended: stops after 2 snapshots without duplicating
    #    the clamped bottom viewport and without hitting y=0.
    append_page = _FakeTimelinePage(
        scroll_height=2400,
        client_height=800,
        views=[
            (0, 800, _turn_html([("t1:0:user", "user", "Q1", "u1")], title="Long Chat")),
            (
                801,
                1599,
                _turn_html(
                    [
                        ("t2:0:user", "user", "Q2", "u2"),
                        ("t2:1:assistant", "assistant", "A2", "a2"),
                    ],
                    title="Long Chat",
                ),
            ),
            (
                1600,
                1600,
                _turn_html(
                    [
                        ("t3:0:user", "user", "Q3", "u3"),
                        ("t3:1:assistant", "assistant", "A3", "a3"),
                    ],
                    title="Long Chat",
                ),
            ),
        ],
    )
    appended_conv = collector._collect_conversation(
        cast(Page, append_page), entry=entry, anchor=anchor
    )
    assert appended_conv.is_incremental is True
    assert appended_conv.matched_prefix_count == 4
    assert [m.content for m in appended_conv.messages] == ["Q3", "A3"]
    assert append_page.content_calls == 2
    assert append_page.scroll_calls == [1600, 920]
    assert 0 not in append_page.scroll_calls

    # 3. Missing anchor (branched/edited history): scans to y=0 once and returns full capture.
    missing_page = _FakeTimelinePage(
        scroll_height=1800,
        client_height=800,
        views=[
            (0, 900, _turn_html([("t1:0:user", "user", "New Q1", "nu1")], title="Long Chat")),
            (901, 1000, _turn_html([("t2:0:user", "user", "New Q2", "nu2")], title="Long Chat")),
        ],
    )
    full_fallback = collector._collect_conversation(
        cast(Page, missing_page), entry=entry, anchor=anchor
    )
    assert full_fallback.is_incremental is False
    assert full_fallback.raw_payload is not None
    assert [m.content for m in full_fallback.messages] == ["New Q1", "New Q2"]
    assert missing_page.scroll_calls == [1000, 320, 0]

    # 4. Brand-new long chat (no anchor): streams top-to-bottom with no duplicate clamped steps.
    new_page = _FakeTimelinePage(
        scroll_height=1800,
        client_height=800,
        views=[
            (0, 679, _turn_html([("t1:0:user", "user", "Start Q1", "s1")], title="Long Chat")),
            (680, 1000, _turn_html([("t2:0:user", "user", "End Q2", "s2")], title="Long Chat")),
        ],
    )
    new_conv = collector._collect_conversation(
        cast(Page, new_page), entry=entry, anchor=None
    )
    assert new_conv.is_incremental is False
    assert new_page.scroll_calls == [0, 680, 1000]
    assert [m.content for m in new_conv.messages] == ["Start Q1", "End Q2"]


def test_collector_bottom_up_max_steps_falls_back_without_truncating_top() -> None:
    """Exiting max_steps when next y would be 0 must fall back rather than truncate top turns."""
    collector = ChatGPTCollector()
    entry = SidebarChatEntry(
        source_conversation_id="c-maxsteps",
        title="Very Long Chat",
        url="https://chatgpt.com/c/c-maxsteps",
    )
    anchor = StoredConversationAnchor(
        source_conversation_id="c-maxsteps",
        title="Very Long Chat",
        content_hash="missing-hash",
        message_count=2,
        tail_messages=[
            StoredMessageAnchor(
                sequence_number=1,
                role=MessageRole.ASSISTANT,
                content_hash=_msg_hash(MessageRole.ASSISTANT, "Deleted reply"),
                source_message_id="gone",
            )
        ],
    )
    # max_scroll_top = 2000 - 800 = 1200, step = 680.
    # With max_steps=2, snapshots occur at y=1200 and y=520; y is decremented to 0 AFTER
    # step 2 without ever snapshotting y=0. Must NOT treat that as reached_top!
    page = _FakeTimelinePage(
        scroll_height=2000,
        client_height=800,
        views=[
            (0, 519, _turn_html([("t1:0:user", "user", "Top Turn", "top1")], title="Very Long")),
            (520, 1199, _turn_html([("t2:0:user", "user", "Mid Turn", "mid1")], title="Very Long")),
            (
                1200,
                1200,
                _turn_html([("t3:0:user", "user", "Bot Turn", "bot1")], title="Very Long"),
            ),
        ],
    )

    conv = collector._collect_incremental_bottom_up(
        cast(Page, page),
        entry=entry,
        anchor=anchor,
        scroll_height=2000,
        client_height=800,
        max_steps=2,
    )
    assert conv.is_incremental is False
    # Verify the fallback ran top-down starting at y=0 and captured the top turn
    # rather than falsely returning a truncated bottom-up scan.
    assert [m.content for m in conv.messages] == ["Top Turn", "Mid Turn"]
    assert page.scroll_calls == [1200, 520, 0, 680]


def test_collector_scroll_meta_preserves_small_client_height() -> None:
    """Real clientHeight < 500 is preserved so max_scroll_top reaches the true bottom."""
    collector = ChatGPTCollector()
    page = _FakeTimelinePage(
        scroll_height=900,
        client_height=300,
        views=[
            (0, 599, _turn_html([("t1:0:user", "user", "Top", "t1")], title="Small")),
            (600, 600, _turn_html([("t2:0:user", "user", "Bottom", "t2")], title="Small")),
        ],
    )
    assert collector._read_scroll_meta(cast(Page, page)) == (900, 300)
    entry = SidebarChatEntry(
        source_conversation_id="c-small",
        title="Small",
        url="https://chatgpt.com/c/c-small",
    )
    conv = collector._collect_conversation(cast(Page, page), entry=entry, anchor=None)
    assert page.scroll_calls[-1] == 600
    assert [m.content for m in conv.messages] == ["Top", "Bottom"]

