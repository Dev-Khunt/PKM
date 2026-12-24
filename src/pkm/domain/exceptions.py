"""Typed domain and collector exceptions."""


class PKMError(Exception):
    """Base exception for all PKM application errors."""


class CollectorError(PKMError):
    """Base exception for errors raised during conversation collection."""

    def __init__(self, message: str, *, diagnostic_path: str | None = None) -> None:
        super().__init__(message)
        self.diagnostic_path = diagnostic_path


class AuthRequiredError(CollectorError):
    """Raised when an account session is missing, expired, or shows a login prompt."""


class BlockedByChallengeError(CollectorError):
    """Raised when an anti-bot challenge (e.g., Cloudflare/CAPTCHA) is detected."""


class ProfileLockedError(CollectorError):
    """Raised when a persistent Chrome profile is already open in another process."""


class CollectionTimeoutError(CollectorError):
    """Raised when page navigation or DOM readiness exceeds configured bounds."""


class DomExtractionError(CollectorError):
    """Raised when expected UI structure cannot be parsed cleanly."""


class AIProviderError(PKMError):
    """Base exception for errors raised by AI providers or AI orchestration."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.error_code = error_code


class AIAuthError(AIProviderError):
    """Raised on missing/invalid API keys or HTTP 401/403 authentication failures."""


class AIRateLimitError(AIProviderError):
    """Raised on HTTP 429 or upstream rate/TPM throttling."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        status_code: int | None = 429,
        error_code: str | None = "rate_limited",
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            model=model,
            status_code=status_code,
            error_code=error_code,
        )
        self.retry_after_seconds = retry_after_seconds


class AIDailyBudgetExceededError(AIProviderError):
    """Raised when a provider's local daily token budget or upstream quota is exhausted."""


class AITransientError(AIProviderError):
    """Raised on transient network errors, timeouts, or 5xx upstream failures."""


class AIStructuredOutputError(AIProviderError):
    """Raised when an AI response cannot be parsed or validated against its schema."""


class SheetsSyncError(PKMError):
    """Base exception for Google Sheets API synchronization errors."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        retryable: bool = False,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class SheetsAuthError(SheetsSyncError):
    """Raised when Google Sheets credentials are missing, invalid, or unauthorized."""


class RunLockError(PKMError):
    """Raised when another PKM orchestration process already holds the run lock."""


