"""Parameterized ChatGPT collector implementing the shared Collector interface."""

import logging
from collections.abc import Collection, Mapping
from pathlib import Path

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from pkm.collectors.base import (
    AccountCollectionResult,
    CollectedConversation,
    Collector,
    StoredConversationAnchor,
)
from pkm.collectors.chatgpt.browser_session import (
    assert_page_accessible,
    open_persistent_chrome_context,
    save_diagnostics,
    wait_for_app_or_gate,
)
from pkm.collectors.chatgpt.conversation_list import (
    SidebarChatEntry,
    read_top_recent_conversations,
)
from pkm.collectors.chatgpt.conversation_parser import (
    ConversationSnapshotAccumulator,
    build_incremental_conversation,
    find_anchor_match,
)
from pkm.config.settings import AccountConfig
from pkm.domain.enums import CollectionStatus
from pkm.domain.exceptions import (
    AuthRequiredError,
    BlockedByChallengeError,
    CollectorError,
    ProfileLockedError,
)

logger = logging.getLogger(__name__)

_MESSAGE_SELECTOR = (
    "[data-message-author-role], "
    "[data-chatgpt-search-unit-key], "
    "[data-user-message-bubble], "
    "[data-chatgpt-assistant-response]"
)
_ASSISTANT_SELECTOR = '[data-chatgpt-assistant-response], [data-message-author-role="assistant"]'
_MAX_SCROLL_STEPS = 150
_MIN_SCROLL_STEP_PX = 200


class ChatGPTCollector(Collector):
    """Collect top-N recent conversations from a configured ChatGPT browser profile."""

    def __init__(
        self,
        *,
        base_url: str = "https://chatgpt.com",
        headless: bool = False,
        timeout_ms: int = 20_000,
        diagnostics_dir: Path = Path("./logs/diagnostics"),
        ignore_conversation_ids: Collection[str] = (),
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headless = headless
        self._timeout_ms = timeout_ms
        self._diagnostics_dir = diagnostics_dir
        self._ignore_conversation_ids: tuple[str, ...] = tuple(ignore_conversation_ids)

    def authenticate(self, account: AccountConfig) -> None:
        """Open a headed Chrome profile so the user can manually sign in."""
        with open_persistent_chrome_context(
            account, headless=False, timeout_ms=self._timeout_ms
        ) as context:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(self._base_url, wait_until="domcontentloaded")
            input(
                f"[{account.account_key}] Complete login/verification in the Chrome window, "
                "then press Enter here to save and close..."
            )

    def collect_recent(
        self,
        account: AccountConfig,
        *,
        top_n: int,
        known_conversations: Mapping[str, StoredConversationAnchor] | None = None,
    ) -> AccountCollectionResult:
        """Collect up to `top_n` most recent conversations for one ChatGPT account."""
        try:
            with open_persistent_chrome_context(
                account, headless=self._headless, timeout_ms=self._timeout_ms
            ) as context:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(self._base_url, wait_until="domcontentloaded")
                wait_for_app_or_gate(page, timeout_ms=self._timeout_ms)
                assert_page_accessible(
                    page,
                    account_key=account.account_key,
                    diagnostics_dir=self._diagnostics_dir,
                )

                entries = read_top_recent_conversations(
                    page,
                    base_url=self._base_url,
                    top_n=top_n,
                    timeout_ms=self._timeout_ms,
                    ignore_conversation_ids=self._ignore_conversation_ids,
                )
                return self._collect_entries(
                    page,
                    account=account,
                    entries=entries,
                    known_conversations=known_conversations,
                )

        except AuthRequiredError as exc:
            logger.warning(
                "Account %s requires manual authentication: %s", account.account_key, exc
            )
            return AccountCollectionResult(
                account_key=account.account_key,
                status=CollectionStatus.AUTH_REQUIRED,
                error_message=str(exc),
                diagnostic_path=Path(exc.diagnostic_path) if exc.diagnostic_path else None,
            )
        except BlockedByChallengeError as exc:
            logger.warning("Account %s hit anti-bot challenge: %s", account.account_key, exc)
            return AccountCollectionResult(
                account_key=account.account_key,
                status=CollectionStatus.BLOCKED,
                error_message=str(exc),
                diagnostic_path=Path(exc.diagnostic_path) if exc.diagnostic_path else None,
            )
        except (ProfileLockedError, PlaywrightTimeoutError, CollectorError) as exc:
            logger.error("Collection failed for %s: %s", account.account_key, exc)
            diag = getattr(exc, "diagnostic_path", None)
            return AccountCollectionResult(
                account_key=account.account_key,
                status=CollectionStatus.FAILED,
                error_message=str(exc),
                diagnostic_path=Path(diag) if diag else None,
            )
        except Exception as exc:
            logger.exception("Unexpected collector error for %s", account.account_key)
            return AccountCollectionResult(
                account_key=account.account_key,
                status=CollectionStatus.FAILED,
                error_message=str(exc),
            )

    def _collect_entries(
        self,
        page: Page,
        *,
        account: AccountConfig,
        entries: list[SidebarChatEntry],
        known_conversations: Mapping[str, StoredConversationAnchor] | None = None,
    ) -> AccountCollectionResult:
        collected: list[CollectedConversation] = []
        errors: list[str] = []
        last_diag: Path | None = None

        for entry in entries:
            try:
                page.goto(entry.url, wait_until="domcontentloaded")
                wait_for_app_or_gate(page, timeout_ms=self._timeout_ms)
                assert_page_accessible(
                    page,
                    account_key=account.account_key,
                    diagnostics_dir=self._diagnostics_dir,
                )
                page.wait_for_selector(
                    _MESSAGE_SELECTOR, timeout=min(self._timeout_ms, 15_000)
                )
                anchor = (
                    known_conversations.get(entry.source_conversation_id)
                    if known_conversations
                    else None
                )
                conversation = self._collect_conversation(page, entry=entry, anchor=anchor)
                collected.append(conversation)
            except (AuthRequiredError, BlockedByChallengeError):
                raise
            except (PlaywrightTimeoutError, CollectorError) as exc:
                logger.warning(
                    "Failed to collect chat %s (%s): %s",
                    entry.source_conversation_id,
                    account.account_key,
                    exc,
                )
                last_diag = save_diagnostics(
                    page,
                    diagnostics_dir=self._diagnostics_dir,
                    account_key=account.account_key,
                    label=f"chat_{entry.source_conversation_id}",
                )
                errors.append(f"{entry.source_conversation_id}: {exc}")

        if errors and collected:
            status = CollectionStatus.PARTIAL
        elif errors and not collected:
            status = CollectionStatus.FAILED
        else:
            status = CollectionStatus.COLLECTED

        return AccountCollectionResult(
            account_key=account.account_key,
            status=status,
            conversations=collected,
            error_message="; ".join(errors) if errors else None,
            diagnostic_path=last_diag,
        )

    def _collect_conversation(
        self,
        page: Page,
        *,
        entry: SidebarChatEntry,
        anchor: StoredConversationAnchor | None,
    ) -> CollectedConversation:
        """Stream DOM snapshots directly into an accumulator with optional anchor stopping."""
        try:
            page.wait_for_selector(_ASSISTANT_SELECTOR, timeout=min(self._timeout_ms, 6_000))
        except PlaywrightTimeoutError:
            pass

        scroll_meta = self._read_scroll_meta(page)
        if not scroll_meta:
            acc = ConversationSnapshotAccumulator()
            acc.add_snapshot(page.content(), direction="down")
            return acc.build_full_conversation(
                source_conversation_id=entry.source_conversation_id,
                source_url=entry.url,
                fallback_title=entry.title,
            )

        scroll_height, client_height = scroll_meta
        if scroll_height <= client_height * 1.2:
            acc = ConversationSnapshotAccumulator()
            acc.add_snapshot(page.content(), direction="down")
            return acc.build_full_conversation(
                source_conversation_id=entry.source_conversation_id,
                source_url=entry.url,
                fallback_title=entry.title,
            )

        if anchor is not None and anchor.tail_messages:
            return self._collect_incremental_bottom_up(
                page,
                entry=entry,
                anchor=anchor,
                scroll_height=scroll_height,
                client_height=client_height,
            )

        return self._collect_full_top_down(
            page,
            entry=entry,
            scroll_height=scroll_height,
            client_height=client_height,
        )

    def _read_scroll_meta(self, page: Page) -> tuple[int, int] | None:
        scroll_meta = page.evaluate(
            """() => {
                const el = document.querySelector('[data-app-action-timeline-scroll]');
                if (!el) return null;
                return { scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
            }"""
        )
        if not scroll_meta:
            return None
        raw_client_height = int(scroll_meta["clientHeight"])
        client_height = raw_client_height if raw_client_height > 0 else 500
        return int(scroll_meta["scrollHeight"]), client_height

    def _read_page_title(self, page: Page) -> str | None:
        title_fn = getattr(page, "title", None)
        if not callable(title_fn):
            return None
        try:
            raw = title_fn()
        except Exception:
            return None
        return raw if isinstance(raw, str) and raw.strip() else None

    def _read_timeline_snapshot(self, page: Page) -> str:
        """Read only the timeline scroll container HTML to avoid full-document IPC overhead."""
        try:
            scoped = page.evaluate(
                """() => {
                    const el = document.querySelector('[data-app-action-timeline-scroll]');
                    return el ? el.innerHTML : null;
                }"""
            )
            if isinstance(scoped, str) and scoped:
                return scoped
        except Exception:
            pass
        return page.content()

    def _scroll_timeline_to(self, page: Page, y: int) -> None:
        page.evaluate(
            """(pos) => {
                const el = document.querySelector('[data-app-action-timeline-scroll]');
                if (el) el.scrollTop = pos;
            }""",
            y,
        )

    def _collect_incremental_bottom_up(
        self,
        page: Page,
        *,
        entry: SidebarChatEntry,
        anchor: StoredConversationAnchor,
        scroll_height: int,
        client_height: int,
        max_steps: int = _MAX_SCROLL_STEPS,
    ) -> CollectedConversation:
        """Scroll upward from the bottom and stop as soon as a persisted anchor matches."""
        self._scroll_timeline_to(page, scroll_height)
        page.wait_for_timeout(150)

        current_height = scroll_height
        refreshed_meta = self._read_scroll_meta(page)
        if refreshed_meta is not None:
            refreshed_height, refreshed_client = refreshed_meta
            client_height = refreshed_client
            if refreshed_height > scroll_height:
                current_height = refreshed_height
                self._scroll_timeline_to(page, current_height)
                page.wait_for_timeout(150)

        # Browsers clamp el.scrollTop to (scrollHeight - clientHeight); start there
        # so step 1 actually moves upward instead of repeating the bottom viewport.
        max_scroll_top = max(current_height - client_height, 0)
        step = max(int(client_height * 0.85), _MIN_SCROLL_STEP_PX)
        acc = ConversationSnapshotAccumulator(initial_title=self._read_page_title(page))
        y = max_scroll_top
        reached_top = False

        for step_idx in range(max_steps):
            if step_idx > 0:
                self._scroll_timeline_to(page, y)
                page.wait_for_timeout(150)

            acc.add_snapshot(self._read_timeline_snapshot(page), direction="up")
            seen_messages = acc.build_messages()
            match = find_anchor_match(seen_messages, anchor)
            if match is not None:
                matched_idx, kept_prefix_count = match
                logger.info(
                    "Incremental anchor matched for chat %s after %d snapshot(s)",
                    entry.source_conversation_id,
                    step_idx + 1,
                )
                return build_incremental_conversation(
                    acc,
                    anchor=anchor,
                    matched_idx=matched_idx,
                    kept_prefix_count=kept_prefix_count,
                    source_conversation_id=entry.source_conversation_id,
                    source_url=entry.url,
                    fallback_title=entry.title,
                    messages=seen_messages,
                )

            if y == 0:
                reached_top = True
                break
            y = max(y - step, 0)

        if reached_top:
            logger.info(
                "Anchor missing for chat %s; using full bottom-up scan without re-scrolling",
                entry.source_conversation_id,
            )
            return acc.build_full_conversation(
                source_conversation_id=entry.source_conversation_id,
                source_url=entry.url,
                fallback_title=entry.title,
            )

        logger.warning(
            "Anchor not found for chat %s within %d upward steps; falling back to top-down scan",
            entry.source_conversation_id,
            max_steps,
        )
        return self._collect_full_top_down(
            page,
            entry=entry,
            scroll_height=current_height,
            client_height=client_height,
            max_steps=max_steps,
        )

    def _collect_full_top_down(
        self,
        page: Page,
        *,
        entry: SidebarChatEntry,
        scroll_height: int,
        client_height: int,
        max_steps: int = _MAX_SCROLL_STEPS,
    ) -> CollectedConversation:
        """Scroll top-to-bottom streaming each snapshot into the accumulator."""
        max_scroll_top = max(scroll_height - client_height, 0)
        step = max(int(client_height * 0.85), _MIN_SCROLL_STEP_PX)
        positions: list[int] = []
        pos = 0
        while len(positions) < max_steps:
            positions.append(pos)
            if pos >= max_scroll_top:
                break
            pos = min(pos + step, max_scroll_top)

        acc = ConversationSnapshotAccumulator(initial_title=self._read_page_title(page))

        for pos in positions:
            self._scroll_timeline_to(page, pos)
            page.wait_for_timeout(150)
            acc.add_snapshot(self._read_timeline_snapshot(page), direction="down")

        return acc.build_full_conversation(
            source_conversation_id=entry.source_conversation_id,
            source_url=entry.url,
            fallback_title=entry.title,
        )
