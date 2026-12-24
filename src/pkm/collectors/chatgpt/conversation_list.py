"""Top-N sidebar conversation list reader for ChatGPT."""

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

logger = logging.getLogger(__name__)

_CHAT_ID_RE = re.compile(r"/c/([A-Za-z0-9-]+)")


def normalize_conversation_id(raw: str) -> str | None:
    """Extract a normalized lowercase ChatGPT conversation ID from a raw ID or `/c/<id>` URL."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _CHAT_ID_RE.search(cleaned)
    if match:
        return match.group(1).lower()
    return cleaned.lower()


@dataclass(frozen=True, slots=True)
class SidebarChatEntry:
    """A recent conversation entry discovered in the ChatGPT sidebar."""

    source_conversation_id: str
    title: str
    url: str


class _SidebarAnchorParser(HTMLParser):
    """Extract ordered `/c/<id>` anchor elements from sidebar/nav HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[tuple[str, str]] = []
        self._current_href: str | None = None
        self._text_parts: list[str] = []


    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        attr_map = dict(attrs)
        href = attr_map.get("href")
        if href and _CHAT_ID_RE.search(href):
            self._current_href = href
            self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._current_href is not None:
            title = " ".join("".join(self._text_parts).split())
            self.entries.append((self._current_href, title))
            self._current_href = None
            self._text_parts = []


def parse_sidebar_html(
    html: str,
    *,
    base_url: str,
    top_n: int,
    ignore_conversation_ids: Collection[str] = (),
) -> list[SidebarChatEntry]:
    """Parse up to `top_n` unique non-ignored `/c/<id>` conversations from page HTML."""
    if top_n <= 0:
        return []

    ignored_ids: frozenset[str] = frozenset(
        norm
        for raw in ignore_conversation_ids
        if (norm := normalize_conversation_id(raw)) is not None
    )

    parser = _SidebarAnchorParser()
    parser.feed(html)

    results: list[SidebarChatEntry] = []
    seen_ids: set[str] = set()
    skipped_ignored = 0
    for href, raw_title in parser.entries:
        match = _CHAT_ID_RE.search(href)
        if not match:
            continue
        chat_id = match.group(1)
        chat_id_key = chat_id.lower()
        if chat_id_key in seen_ids:
            continue
        seen_ids.add(chat_id_key)
        if chat_id_key in ignored_ids:
            skipped_ignored += 1
            continue
        results.append(
            SidebarChatEntry(
                source_conversation_id=chat_id,
                title=raw_title or "Untitled Conversation",
                url=urljoin(base_url.rstrip("/") + "/", href.lstrip("/")),
            )
        )
        if len(results) >= top_n:
            break

    if skipped_ignored > 0:
        # Log only the count; never expose private ignored conversation IDs or titles.
        logger.info("Skipped %d ignored sidebar conversation(s).", skipped_ignored)

    return results


def read_top_recent_conversations(
    page: Page,
    *,
    base_url: str,
    top_n: int,
    timeout_ms: int,
    ignore_conversation_ids: Collection[str] = (),
) -> list[SidebarChatEntry]:
    """Wait briefly for sidebar chat links on the live page and return top-N non-ignored entries."""
    try:
        page.wait_for_selector('a[href*="/c/"]', timeout=min(timeout_ms, 10_000))
    except PlaywrightTimeoutError:
        # An account with zero chats or collapsed sidebar returns an empty list cleanly.
        return []

    return parse_sidebar_html(
        page.content(),
        base_url=base_url,
        top_n=top_n,
        ignore_conversation_ids=ignore_conversation_ids,
    )

