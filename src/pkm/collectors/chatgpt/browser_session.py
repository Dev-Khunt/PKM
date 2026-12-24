"""Playwright persistent Chrome session management and auth/challenge detection."""

import logging
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from pkm.config.logging import mask_secrets
from pkm.config.settings import AccountConfig
from pkm.domain.exceptions import (
    AuthRequiredError,
    BlockedByChallengeError,
    ProfileLockedError,
)
from pkm.utils.dates import utc_now

logger = logging.getLogger(__name__)

_CHALLENGE_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "verify you are human",
)
# ChatGPT's authenticated pages embed passive `/cdn-cgi/challenge-platform/scripts/jsd/`
# telemetry, so never treat `challenge-platform` alone as a blocking challenge.
_CHALLENGE_HTML_MARKERS: tuple[str, ...] = (
    "cf-turnstile",
    "verify you are human",
    "cf-challenge",
    'id="challenge-form"',
    'id="cf-please-wait"',
    "hcaptcha",
    "g-recaptcha",
)
_AUTH_URL_MARKERS: tuple[str, ...] = (
    "/auth/login",
    "auth.openai.com",
    "auth0.com",
)
_AUTH_HTML_MARKERS: tuple[str, ...] = (
    'data-testid="login-button"',
    'data-testid="signup-button"',
    "log in or sign up",
    "welcome back",
)
_APP_READY_SELECTOR = (
    'a[href*="/c/"], '
    "[data-sidebar-chatgpt-conversation-key], "
    "[data-message-author-role], "
    "[data-chatgpt-search-unit-key], "
    "[data-user-message-bubble], "
    "[data-chatgpt-assistant-response], "
    '[data-testid="login-button"], '
    ".cf-turnstile, "
    "#challenge-form"
)


def ensure_secure_profile_dir(profile_dir: Path) -> None:
    """Ensure browser profile directory exists with owner-only permissions (0700)."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)


def check_profile_not_locked(profile_dir: Path) -> None:
    """Fail fast if Chrome's SingletonLock indicates the profile is currently open."""
    lock_file = profile_dir / "SingletonLock"
    if lock_file.exists() or lock_file.is_symlink():
        raise ProfileLockedError(
            f"Browser profile {profile_dir} appears to be open in another window. "
            "Close that browser before running collection."
        )


def wait_for_app_or_gate(page: Page, *, timeout_ms: int) -> None:
    """Wait briefly for React hydration to render either app UI or a login/challenge gate."""
    try:
        page.wait_for_selector(_APP_READY_SELECTOR, timeout=min(timeout_ms, 12_000))
    except PlaywrightTimeoutError:
        # Proceed to inspection/diagnostics if neither UI nor gate appeared in time.
        return


def detect_auth_or_challenge(
    *, url: str, title: str, html: str
) -> tuple[str, str] | None:
    """Detect login prompts or anti-bot challenges without attempting any bypass.

    Returns `("blocked", reason)` or `("auth_required", reason)` when triggered,
    or `None` when the page looks authenticated and unchallenged.
    """
    lowered_url = url.lower()
    lowered_title = title.lower()
    lowered_html = html.lower()

    for marker in _CHALLENGE_TITLE_MARKERS:
        if marker in lowered_title:
            return ("blocked", f"Anti-bot challenge detected in page title ({marker!r}).")

    for marker in _CHALLENGE_HTML_MARKERS:
        if marker in lowered_html:
            return ("blocked", f"Anti-bot challenge detected on page ({marker!r}).")

    for marker in _AUTH_URL_MARKERS:
        if marker in lowered_url:
            return ("auth_required", f"Redirected to login URL ({url}).")

    has_app_shell = (
        'href="/c/' in lowered_html
        or "data-sidebar-chatgpt-conversation-key" in lowered_html
        or "data-message-author-role" in lowered_html
        or "data-chatgpt-search-unit-key" in lowered_html
        or "data-composer-markdown" in lowered_html
        or 'aria-label="chat history"' in lowered_html
    )
    if not has_app_shell:
        for marker in _AUTH_HTML_MARKERS:
            if marker in lowered_html:
                return (
                    "auth_required",
                    "ChatGPT session is not authenticated; manual login required.",
                )

    return None


def assert_page_accessible(
    page: Page,
    *,
    account_key: str,
    diagnostics_dir: Path,
) -> None:
    """Raise AuthRequiredError or BlockedByChallengeError if page is gated."""
    detection = detect_auth_or_challenge(
        url=page.url,
        title=page.title(),
        html=page.content(),
    )
    if detection is None:
        return

    kind, reason = detection
    diag_path = save_diagnostics(
        page, diagnostics_dir=diagnostics_dir, account_key=account_key, label=kind
    )
    if kind == "blocked":
        raise BlockedByChallengeError(reason, diagnostic_path=str(diag_path))
    raise AuthRequiredError(reason, diagnostic_path=str(diag_path))


def _prune_old_diagnostics(diagnostics_dir: Path, *, max_retained: int = 10) -> None:
    """Keep only the most recent `max_retained` diagnostic directories."""
    if max_retained <= 0 or not diagnostics_dir.exists():
        return
    subdirs = sorted(
        (entry for entry in diagnostics_dir.iterdir() if entry.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in subdirs[max_retained:]:
        shutil.rmtree(stale, ignore_errors=True)


def save_diagnostics(
    page: Page,
    *,
    diagnostics_dir: Path,
    account_key: str,
    label: str,
    max_retained: int = 10,
) -> Path:
    """Save secret-scrubbed HTML and screenshot diagnostics with 0700/0600 permissions."""
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(diagnostics_dir, 0o700)

    timestamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    target_dir = diagnostics_dir / f"{account_key}_{label}_{timestamp}"
    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(target_dir, 0o700)

    html_path = target_dir / "page.html"
    png_path = target_dir / "screenshot.png"
    try:
        scrubbed_html = mask_secrets(page.content())
        html_path.write_text(scrubbed_html, encoding="utf-8")
        if os.name == "posix":
            os.chmod(html_path, 0o600)
    except Exception:
        logger.warning("Failed to capture diagnostic HTML for %s", account_key, exc_info=True)
    try:
        page.screenshot(path=str(png_path), full_page=False)
        if os.name == "posix" and png_path.exists():
            os.chmod(png_path, 0o600)
    except Exception:
        logger.warning("Failed to capture diagnostic screenshot for %s", account_key, exc_info=True)

    _prune_old_diagnostics(diagnostics_dir, max_retained=max_retained)
    return target_dir


@contextmanager
def open_persistent_chrome_context(
    account: AccountConfig,
    *,
    headless: bool,
    timeout_ms: int,
) -> Iterator[BrowserContext]:
    """Open a Playwright Sync persistent Chrome context isolated per account."""
    ensure_secure_profile_dir(account.profile_dir)
    check_profile_not_locked(account.profile_dir)

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            user_data_dir=str(account.profile_dir),
            channel="chrome",
            headless=headless,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        context.set_default_timeout(timeout_ms)
        try:
            yield context
        finally:
            context.close()
