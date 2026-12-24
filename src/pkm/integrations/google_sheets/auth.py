"""Google Service Account authentication using httpx transport (no requests dependency)."""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, Self, cast

import google.auth.exceptions
import google.auth.transport
import httpx
from google.oauth2 import service_account

from pkm.config.logging import mask_secrets
from pkm.domain.exceptions import SheetsAuthError, SheetsSyncError

logger = logging.getLogger(__name__)

SHEETS_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/spreadsheets",)


class TokenProvider(Protocol):
    """Protocol supplying OAuth2 bearer access tokens for Google Sheets API requests."""

    def get_access_token(self) -> str:
        """Return a valid OAuth2 bearer access token."""
        ...

    def close(self) -> None:
        """Release any underlying HTTP resources."""
        ...


class StaticTokenProvider:
    """In-memory bearer token provider for offline tests."""

    def __init__(self, token: str = "test-sheets-token") -> None:
        self._token = token

    def get_access_token(self) -> str:
        """Return the configured static token."""
        return self._token

    def close(self) -> None:
        """No-op resource cleanup."""


class _HttpxAuthResponse(google.auth.transport.Response):
    """Minimal google.auth.transport.Response wrapper around httpx.Response."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    @property
    def status(self) -> int:
        return self._response.status_code

    @property
    def headers(self) -> Mapping[str, str]:
        return self._response.headers

    @property
    def data(self) -> bytes:
        return self._response.content


class _HttpxAuthRequest(google.auth.transport.Request):
    """Synchronous google.auth.transport.Request backed by httpx.Client."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> _HttpxAuthResponse:
        try:
            response = self._client.request(
                method=method,
                url=url,
                content=body,
                headers=headers,
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise google.auth.exceptions.TransportError(  # type: ignore[no-untyped-call]
                f"OAuth token HTTP transport error: {type(exc).__name__}"
            ) from exc
        return _HttpxAuthResponse(response)


class ServiceAccountTokenProvider:
    """Loads Google Service Account JSON credentials and caches OAuth2 bearer tokens."""

    def __init__(
        self,
        credentials_path: Path,
        *,
        scopes: tuple[str, ...] = SHEETS_SCOPES,
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._credentials_path = credentials_path
        self._scopes = scopes
        self._http_client = httpx.Client(timeout=timeout_seconds, transport=transport)
        self._auth_request = _HttpxAuthRequest(self._http_client)
        self._credentials = self._load_credentials(credentials_path, scopes)

    @staticmethod
    def _load_credentials(
        credentials_path: Path, scopes: tuple[str, ...]
    ) -> service_account.Credentials:
        if not credentials_path.exists():
            raise SheetsAuthError(
                f"Google service account credentials file not found: {credentials_path}",
                error_code="missing_credentials",
            )
        if not credentials_path.is_file():
            raise SheetsAuthError(
                f"Google service account credentials path is not a regular file: "
                f"{credentials_path}",
                error_code="invalid_credentials_path",
            )

        if os.name == "posix":
            try:
                mode = stat.S_IMODE(credentials_path.stat().st_mode)
                if mode & 0o077:
                    logger.warning(
                        "Service account key file %s has permissive mode %04o; "
                        "restrict it with `chmod 600`.",
                        credentials_path,
                        mode,
                    )
            except OSError:
                pass

        try:
            credentials = cast(
                service_account.Credentials,
                service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
                    str(credentials_path),
                    scopes=list(scopes),
                ),
            )
        except (OSError, ValueError, google.auth.exceptions.GoogleAuthError) as exc:
            raise SheetsAuthError(
                f"Failed to load Google service account credentials from {credentials_path}: "
                f"{mask_secrets(str(exc))}",
                error_code="invalid_credentials",
            ) from exc
        return credentials

    def get_access_token(self) -> str:
        """Return a cached valid OAuth2 access token, refreshing only when expired."""
        if not self._credentials.valid or not self._credentials.token:
            try:
                self._credentials.refresh(self._auth_request)  # type: ignore[no-untyped-call]
            except google.auth.exceptions.TransportError as exc:
                raise SheetsSyncError(
                    f"Temporary network failure refreshing Google OAuth token: "
                    f"{mask_secrets(str(exc))}",
                    error_code="oauth_transport_error",
                    retryable=True,
                ) from exc
            except google.auth.exceptions.GoogleAuthError as exc:
                raise SheetsAuthError(
                    f"Google service account authentication failed: {mask_secrets(str(exc))}",
                    error_code="oauth_refresh_failed",
                ) from exc

        token = self._credentials.token
        if not isinstance(token, str) or not token:
            raise SheetsAuthError(
                "Google OAuth refresh returned an empty access token.",
                error_code="empty_access_token",
            )
        return token

    def close(self) -> None:
        """Close the internal HTTP client used for OAuth token exchanges."""
        self._http_client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
