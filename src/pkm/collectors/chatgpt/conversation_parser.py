"""DOM HTML parser for ChatGPT conversation pages."""

import re
from html.parser import HTMLParser
from typing import Literal

from pkm.collectors.base import (
    CollectedConversation,
    CollectedMessage,
    StoredConversationAnchor,
    StoredMessageAnchor,
    build_raw_payload,
    compute_conversation_hash,
    sha256_text,
)
from pkm.domain.enums import MessageRole
from pkm.domain.exceptions import DomExtractionError

_ROLE_MAP: dict[str, MessageRole] = {
    "user": MessageRole.USER,
    "assistant": MessageRole.ASSISTANT,
    "system": MessageRole.SYSTEM,
    "tool": MessageRole.TOOL,
}
_LANG_CLASS_RE = re.compile(r"language-([A-Za-z0-9_+-]+)")
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_SKIP_TAGS = frozenset({"button", "svg", "style", "script", "noscript"})


def _extract_unit_info(
    attr_map: dict[str, str | None],
) -> tuple[str | None, MessageRole, str | None] | None:
    """Extract (dedup_key, role, message_id) from legacy or current ChatGPT turn attributes."""
    legacy_role = attr_map.get("data-message-author-role")
    if legacy_role:
        mapped = _ROLE_MAP.get(legacy_role.strip().lower())
        if mapped is not None:
            msg_id = attr_map.get("data-message-id")
            return msg_id, mapped, msg_id

    unit_key = attr_map.get("data-chatgpt-search-unit-key")
    if unit_key:
        role_token = unit_key.rsplit(":", maxsplit=1)[-1].strip().lower()
        mapped = _ROLE_MAP.get(role_token)
        if mapped is not None:
            raw_ids = (attr_map.get("data-chatgpt-search-message-ids") or "").strip()
            first_id = raw_ids.split()[0] if raw_ids else None
            return unit_key, mapped, first_id

    return None


def _should_skip_subtree(tag: str, attr_map: dict[str, str | None]) -> bool:
    """Return True for non-content UI elements (buttons, SVGs, sr-only labels, toolbars)."""
    if tag in _SKIP_TAGS:
        return True
    if "hidden" in attr_map:
        return True
    if attr_map.get("data-markdown-copy") == "exclude":
        return True
    classes = (attr_map.get("class") or "").split()
    return "sr-only" in classes


class _MessageBlockParser(HTMLParser):
    """Parse message turns (2026 & legacy ChatGPT DOM) while preserving code fences."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.page_title: str | None = None
        self.messages: list[tuple[str | None, MessageRole, str | None, str]] = []

        self._in_head = False
        self._in_title = False
        self._title_parts: list[str] = []

        self._msg_depth = 0
        self._msg_unit_key: str | None = None
        self._msg_role: MessageRole | None = None
        self._msg_id: str | None = None
        self._msg_parts: list[str] = []

        self._skip_depth = 0
        self._pre_depth = 0
        self._in_code = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "head":
            self._in_head = True
            return
        if tag == "title" and self._in_head and self._msg_depth == 0:
            self._in_title = True
            self._title_parts = []
            return

        is_void = tag in _VOID_TAGS

        if self._msg_depth == 0:
            detected = _extract_unit_info(attr_map)
            if detected is not None:
                self._msg_depth = 1
                self._msg_unit_key, self._msg_role, self._msg_id = detected
                self._msg_parts = []
            return

        if not is_void:
            self._msg_depth += 1

        if self._skip_depth > 0:
            if not is_void:
                self._skip_depth += 1
            return

        if _should_skip_subtree(tag, attr_map):
            if not is_void:
                self._skip_depth = 1
            return

        if tag == "pre":
            self._pre_depth += 1
        elif tag == "code" and self._pre_depth > 0:
            self._in_code = True
            classes = attr_map.get("class") or ""
            lang_match = _LANG_CLASS_RE.search(classes)
            lang_label = lang_match.group(1) if lang_match else ""
            self._msg_parts.append(f"\n```{lang_label}\n")
        elif tag in {"p", "li", "h1", "h2", "h3", "h4", "blockquote", "tr"}:
            if self._pre_depth == 0:
                self._msg_parts.append("\n")
        elif tag == "br" and self._pre_depth == 0:
            self._msg_parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br" and self._msg_depth > 0 and self._skip_depth == 0 and self._pre_depth == 0:
            self._msg_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        elif self._msg_depth > 0 and self._skip_depth == 0:
            self._msg_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._in_head = False
            return
        if tag == "title" and self._in_title:
            self._in_title = False
            title = " ".join("".join(self._title_parts).split())
            if title and self.page_title is None:
                self.page_title = title
            return

        if tag in _VOID_TAGS or self._msg_depth == 0:
            return

        if self._skip_depth > 0:
            self._skip_depth -= 1
        else:
            if tag == "code" and self._in_code and self._pre_depth > 0:
                self._in_code = False
                self._msg_parts.append("\n```\n")
            elif tag == "pre" and self._pre_depth > 0:
                self._pre_depth -= 1
            elif tag in {"p", "li", "h1", "h2", "h3", "h4", "blockquote", "tr"}:
                if self._pre_depth == 0:
                    self._msg_parts.append("\n")

        self._msg_depth -= 1
        if self._msg_depth == 0 and self._msg_role is not None:
            raw_text = "".join(self._msg_parts)
            cleaned = _clean_message_text(raw_text)
            if cleaned:
                self.messages.append(
                    (self._msg_unit_key, self._msg_role, self._msg_id, cleaned)
                )
            self._msg_unit_key = None
            self._msg_role = None
            self._msg_id = None
            self._msg_parts = []
            self._skip_depth = 0
            self._pre_depth = 0
            self._in_code = False


def _clean_message_text(raw: str) -> str:
    """Normalize excessive blank lines without stripping indentation inside code blocks."""
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def parse_conversation_html(
    html: str,
    *,
    source_conversation_id: str | None = None,
    source_url: str | None = None,
    fallback_title: str = "Untitled Conversation",
) -> CollectedConversation:
    """Extract ordered messages and metadata from a single ChatGPT conversation HTML."""
    return merge_conversation_snapshots(
        [html],
        source_conversation_id=source_conversation_id,
        source_url=source_url,
        fallback_title=fallback_title,
    )


def _parse_turn_slot(unit_key: str | None, fallback_seq: int) -> tuple[str, int] | None:
    """Split `turn_uuid:index:role` into `(turn_uuid, index)` for chronological ordering."""
    if not unit_key or ":" not in unit_key:
        return None
    parts = unit_key.split(":")
    if len(parts) < 3:
        return None
    turn_id = parts[0]
    try:
        sub_idx = int(parts[1])
    except ValueError:
        sub_idx = fallback_seq
    return turn_id, sub_idx


def _merge_ordered_keys(
    existing_keys: list[str],
    snapshot_keys: list[str],
    *,
    direction: Literal["down", "up"],
) -> None:
    """Insert unseen turn keys from one snapshot while preserving chronological order."""
    known = set(existing_keys)
    idx = 0
    total = len(snapshot_keys)
    while idx < total:
        if snapshot_keys[idx] in known:
            idx += 1
            continue

        run_start = idx
        while idx < total and snapshot_keys[idx] not in known:
            idx += 1
        run = snapshot_keys[run_start:idx]

        # Prefer anchoring immediately before the next already-seen turn in this snapshot.
        next_seen = next(
            (key for key in snapshot_keys[idx:] if key in known),
            None,
        )
        if next_seen is not None:
            insert_at = existing_keys.index(next_seen)
            existing_keys[insert_at:insert_at] = run
        else:
            prev_seen = next(
                (key for key in reversed(snapshot_keys[:run_start]) if key in known),
                None,
            )
            if prev_seen is not None:
                insert_at = existing_keys.index(prev_seen) + 1
                existing_keys[insert_at:insert_at] = run
            elif direction == "up":
                existing_keys[0:0] = run
            else:
                existing_keys.extend(run)

        known.update(run)


class ConversationSnapshotAccumulator:
    """Incrementally parse scroll snapshots and discard raw HTML immediately."""

    def __init__(self, *, initial_title: str | None = None) -> None:
        self._resolved_title: str | None = (
            initial_title.strip() if initial_title and initial_title.strip() else None
        )
        self._ordered_turn_keys: list[str] = []
        self._turn_slots: dict[str, dict[str, tuple[int, MessageRole, str | None, str, str]]] = {}

    def add_snapshot(self, html: str, *, direction: Literal["down", "up"] = "down") -> None:
        """Parse one DOM snapshot into structured turns and drop the raw HTML."""
        parser = _MessageBlockParser()
        parser.feed(html)
        if self._resolved_title is None and parser.page_title:
            self._resolved_title = parser.page_title

        snapshot_turn_keys: list[str] = []
        seen_in_snapshot: set[str] = set()
        for idx, (unit_key, role, source_msg_id, content) in enumerate(parser.messages):
            dedup_key = unit_key or f"{role.value}:{sha256_text(content)}"
            parsed_slot = _parse_turn_slot(unit_key, idx)
            if parsed_slot is not None:
                turn_key, sub_idx = parsed_slot
            else:
                turn_key, sub_idx = dedup_key, 0

            if turn_key not in seen_in_snapshot:
                seen_in_snapshot.add(turn_key)
                snapshot_turn_keys.append(turn_key)

            slots = self._turn_slots.setdefault(turn_key, {})
            existing = slots.get(dedup_key)
            if existing is None or len(content) > len(existing[3]):
                prev_id = existing[2] if existing is not None else None
                slots[dedup_key] = (
                    sub_idx,
                    role,
                    source_msg_id or prev_id,
                    content,
                    sha256_text(f"{role.value}:{content}"),
                )

        if snapshot_turn_keys:
            _merge_ordered_keys(
                self._ordered_turn_keys, snapshot_turn_keys, direction=direction
            )

    def resolve_title(self, fallback_title: str) -> str:
        """Resolve the conversation title, stripping UI suffix noise."""
        title = self._resolved_title or fallback_title
        if title.endswith(" | ChatGPT"):
            title = title[: -len(" | ChatGPT")].strip() or fallback_title
        if title == "ChatGPT":
            title = fallback_title
        return title

    def build_messages(self) -> list[CollectedMessage]:
        """Return currently accumulated messages in chronological order using cached hashes."""
        collected_messages: list[CollectedMessage] = []
        seq = 0
        for turn_key in self._ordered_turn_keys:
            slots = sorted(self._turn_slots[turn_key].values(), key=lambda item: item[0])
            for _, role, source_msg_id, content, cached_hash in slots:
                collected_messages.append(
                    CollectedMessage(
                        role=role,
                        content=content,
                        sequence_number=seq,
                        source_message_id=source_msg_id,
                        content_hash=cached_hash,
                    )
                )
                seq += 1
        return collected_messages

    def build_full_conversation(
        self,
        *,
        source_conversation_id: str | None = None,
        source_url: str | None = None,
        fallback_title: str = "Untitled Conversation",
    ) -> CollectedConversation:
        """Finalize accumulated turns into a full CollectedConversation payload."""
        if not self._ordered_turn_keys:
            raise DomExtractionError(
                f"No messages found in conversation page ({source_url or source_conversation_id})."
            )

        title = self.resolve_title(fallback_title)
        collected_messages = self.build_messages()
        content_hash = compute_conversation_hash(title, collected_messages)
        raw_payload = build_raw_payload(
            source_conversation_id=source_conversation_id,
            source_url=source_url,
            title=title,
            messages=collected_messages,
        )
        return CollectedConversation(
            source_conversation_id=source_conversation_id,
            title=title,
            source_url=source_url,
            messages=collected_messages,
            raw_payload=raw_payload,
            content_hash=content_hash,
        )


def _anchor_message_matches(
    scraped: CollectedMessage, target: StoredMessageAnchor
) -> bool:
    """Compare a scraped message against a persisted anchor message."""
    if scraped.role != target.role or scraped.content_hash != target.content_hash:
        return False
    if scraped.source_message_id is not None and target.source_message_id is not None:
        return scraped.source_message_id == target.source_message_id
    return True


def _match_anchor_at(
    messages: list[CollectedMessage],
    target: StoredMessageAnchor,
    prev_target: StoredMessageAnchor | None,
) -> tuple[int, int] | None:
    """Find the rightmost verified match for `target` in `messages`."""
    for idx in range(len(messages) - 1, -1, -1):
        candidate = messages[idx]
        if not _anchor_message_matches(candidate, target):
            continue

        if candidate.source_message_id is not None and target.source_message_id is not None:
            return idx, target.sequence_number + 1

        # Without IDs on both sides, require a 2-message consecutive match when available.
        if prev_target is not None:
            if idx > 0 and _anchor_message_matches(messages[idx - 1], prev_target):
                return idx, target.sequence_number + 1
            continue

        return idx, target.sequence_number + 1

    return None


def find_anchor_match(
    messages: list[CollectedMessage], anchor: StoredConversationAnchor
) -> tuple[int, int] | None:
    """Locate a persisted tail anchor in scraped messages.

    Returns `(matched_index_in_messages, kept_prefix_count)` or `None`.
    """
    tail = anchor.tail_messages
    if not messages or not tail:
        return None

    last_target = tail[-1]
    prev_target = tail[-2] if len(tail) >= 2 else None

    exact_match = _match_anchor_at(messages, last_target, prev_target)
    if exact_match is not None:
        return exact_match

    # Only fall back to tail[-2] when there is positive evidence that tail[-1]
    # was edited or regenerated in place (same source_message_id mounted with
    # different content/role). Otherwise tail[-1] may simply be unhydrated yet,
    # and anchoring on tail[-2] would delete it during incremental persistence.
    if prev_target is None or last_target.source_message_id is None:
        return None

    last_id_present = any(
        msg.source_message_id == last_target.source_message_id for msg in messages
    )
    if not last_id_present:
        return None

    prev_of_prev = tail[-3] if len(tail) >= 3 else None
    return _match_anchor_at(messages, prev_target, prev_of_prev)


def build_incremental_conversation(
    accumulator: ConversationSnapshotAccumulator,
    *,
    anchor: StoredConversationAnchor,
    matched_idx: int,
    kept_prefix_count: int,
    source_conversation_id: str | None,
    source_url: str | None,
    fallback_title: str,
    messages: list[CollectedMessage] | None = None,
) -> CollectedConversation:
    """Build an incremental CollectedConversation containing only new tail messages."""
    title = accumulator.resolve_title(fallback_title)
    all_seen = messages if messages is not None else accumulator.build_messages()
    new_tail = all_seen[matched_idx + 1 :]

    if not new_tail and kept_prefix_count == anchor.message_count and title == anchor.title:
        return CollectedConversation(
            source_conversation_id=source_conversation_id,
            title=title,
            source_url=source_url,
            messages=[],
            raw_payload=None,
            content_hash=anchor.content_hash,
            is_incremental=True,
            matched_prefix_count=kept_prefix_count,
        )

    return CollectedConversation(
        source_conversation_id=source_conversation_id,
        title=title,
        source_url=source_url,
        messages=new_tail,
        raw_payload=None,
        content_hash="",
        is_incremental=True,
        matched_prefix_count=kept_prefix_count,
    )


def merge_conversation_snapshots(
    html_snapshots: list[str],
    *,
    source_conversation_id: str | None = None,
    source_url: str | None = None,
    fallback_title: str = "Untitled Conversation",
) -> CollectedConversation:
    """Merge multiple scroll-captured HTML snapshots of a virtualized chat in order."""
    accumulator = ConversationSnapshotAccumulator()
    for html in html_snapshots:
        accumulator.add_snapshot(html, direction="down")
    return accumulator.build_full_conversation(
        source_conversation_id=source_conversation_id,
        source_url=source_url,
        fallback_title=fallback_title,
    )
