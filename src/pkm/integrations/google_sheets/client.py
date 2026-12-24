"""Synchronous Google Sheets API v4 REST client over httpx with bounded retries."""

from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import quote

import httpx

from pkm.config.logging import mask_secrets
from pkm.domain.exceptions import SheetsAuthError, SheetsSyncError
from pkm.integrations.google_sheets.auth import TokenProvider

logger = logging.getLogger(__name__)

SHEETS_API_BASE_URL = "https://sheets.googleapis.com/v4/spreadsheets"
_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True, slots=True)
class SheetsRetryPolicy:
    """Parameters governing bounded backoff retries for Google Sheets transient errors."""

    max_retries: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0
    jitter_ratio: float = 0.25


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def _extract_google_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        return mask_secrets(text[:300]) if text else f"HTTP {response.status_code}"

    if isinstance(payload, dict):
        error_obj = payload.get("error")
        if isinstance(error_obj, dict):
            message = error_obj.get("message")
            if isinstance(message, str) and message.strip():
                return mask_secrets(message.strip()[:500])
    return f"HTTP {response.status_code}"


class GoogleSheetsClient:
    """Thin, typed synchronous client for batched Google Sheets API v4 operations."""

    def __init__(
        self,
        *,
        spreadsheet_id: str,
        token_provider: TokenProvider,
        timeout_seconds: float = 30.0,
        retry_policy: SheetsRetryPolicy | None = None,
        base_url: str = SHEETS_API_BASE_URL,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        cleaned_id = spreadsheet_id.strip()
        if not cleaned_id or not _SPREADSHEET_ID_RE.fullmatch(cleaned_id):
            raise SheetsSyncError(
                "Invalid or missing GOOGLE_SHEETS_SPREADSHEET_ID.",
                error_code="invalid_spreadsheet_id",
            )
        self._spreadsheet_id = cleaned_id
        self._token_provider = token_provider
        self._retry_policy = retry_policy or SheetsRetryPolicy()
        self._base_url = base_url.rstrip("/")
        self._sleep = sleep
        self._rand = rand
        self._client = httpx.Client(timeout=timeout_seconds, transport=transport)

    @property
    def spreadsheet_id(self) -> str:
        """Return the validated target spreadsheet ID."""
        return self._spreadsheet_id

    def close(self) -> None:
        """Close the HTTP connection pool and token provider resources."""
        try:
            self._client.close()
        finally:
            self._token_provider.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _request_once(
        self,
        method: str,
        path_suffix: str = "",
        *,
        params: list[tuple[str, str]] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = self._token_provider.get_access_token()
        url = f"{self._base_url}/{quote(self._spreadsheet_id, safe='')}{path_suffix}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        try:
            response = self._client.request(
                method=method,
                url=url,
                params=tuple(params) if params is not None else None,
                json=json_body,
                headers=headers,
            )
        except httpx.TimeoutException as exc:
            raise SheetsSyncError(
                f"Google Sheets API request timed out: {type(exc).__name__}",
                error_code="timeout",
                retryable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise SheetsSyncError(
                f"Google Sheets API network error: {type(exc).__name__}",
                error_code="network_error",
                retryable=True,
            ) from exc

        status = response.status_code
        if 200 <= status < 300:
            if not response.content:
                return {}
            try:
                parsed = response.json()
            except ValueError as exc:
                raise SheetsSyncError(
                    "Google Sheets API returned non-JSON success response.",
                    status_code=status,
                    error_code="invalid_response",
                ) from exc
            if not isinstance(parsed, dict):
                raise SheetsSyncError(
                    "Google Sheets API returned unexpected JSON payload type.",
                    status_code=status,
                    error_code="invalid_response",
                )
            return parsed

        detail = _extract_google_error_message(response)
        if status in (401, 403):
            raise SheetsAuthError(
                f"Google Sheets authorization failed ({status}): {detail}. "
                "Verify the service account key and confirm the spreadsheet is shared as Editor.",
                status_code=status,
                error_code="unauthorized" if status == 401 else "forbidden",
            )
        if status == 404:
            raise SheetsSyncError(
                f"Google Spreadsheet not found (404): {detail}",
                status_code=404,
                error_code="not_found",
                retryable=False,
            )
        if status == 429:
            raise SheetsSyncError(
                f"Google Sheets API rate limit exceeded (429): {detail}",
                status_code=429,
                error_code="rate_limited",
                retryable=True,
                retry_after_seconds=_parse_retry_after(response.headers.get("Retry-After")),
            )
        if 500 <= status < 600:
            raise SheetsSyncError(
                f"Google Sheets API server error ({status}): {detail}",
                status_code=status,
                error_code="server_error",
                retryable=True,
            )
        raise SheetsSyncError(
            f"Google Sheets API rejected request ({status}): {detail}",
            status_code=status,
            error_code="client_error",
            retryable=False,
        )

    def _request(
        self,
        method: str,
        path_suffix: str = "",
        *,
        params: list[tuple[str, str]] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        policy = self._retry_policy
        attempt = 0
        while True:
            try:
                return self._request_once(
                    method, path_suffix, params=params, json_body=json_body
                )
            except SheetsSyncError as exc:
                if not exc.retryable or attempt >= policy.max_retries:
                    raise
                base_delay = min(
                    policy.max_delay_seconds,
                    policy.base_delay_seconds * (2**attempt),
                )
                if exc.retry_after_seconds is not None and exc.retry_after_seconds > 0:
                    base_delay = min(
                        policy.max_delay_seconds,
                        max(base_delay, exc.retry_after_seconds),
                    )
                jitter_span = base_delay * policy.jitter_ratio
                delay = max(0.0, base_delay + ((self._rand() * 2.0 - 1.0) * jitter_span))
                logger.warning(
                    "Retryable Google Sheets error (%s) on attempt %d/%d; retrying in %.2fs",
                    exc.error_code or "transient",
                    attempt + 1,
                    policy.max_retries,
                    delay,
                )
                self._sleep(delay)
                attempt += 1

    def get_sheet_titles(self) -> set[str]:
        """Fetch only the sheet tab titles using a minimal partial-response fields mask."""
        payload = self._request(
            "GET",
            params=[("fields", "sheets.properties.title")],
        )
        sheets = payload.get("sheets")
        if not isinstance(sheets, list):
            return set()
        titles: set[str] = set()
        for sheet in sheets:
            if not isinstance(sheet, dict):
                continue
            props = sheet.get("properties")
            if isinstance(props, dict) and isinstance(props.get("title"), str):
                titles.add(props["title"])
        return titles

    def ensure_sheets_exist(
        self, tab_names: Sequence[str], *, freeze_header_row: bool = True
    ) -> list[str]:
        """Create any missing tabs in a single spreadsheets.batchUpdate call."""
        existing = self.get_sheet_titles()
        missing = [name for name in tab_names if name not in existing]
        if not missing:
            return []

        requests: list[dict[str, Any]] = []
        for name in missing:
            properties: dict[str, Any] = {"title": name}
            if freeze_header_row:
                properties["gridProperties"] = {"frozenRowCount": 1}
            requests.append({"addSheet": {"properties": properties}})

        self._request("POST", ":batchUpdate", json_body={"requests": requests})
        logger.info("Created missing Google Sheets tabs: %s", ", ".join(missing))
        return missing

    def batch_get_values(self, ranges: Sequence[str]) -> list[list[list[str]]]:
        """Read multiple A1 ranges in one values.batchGet request."""
        if not ranges:
            return []
        params: list[tuple[str, str]] = [("ranges", rng) for rng in ranges]
        params.append(("valueRenderOption", "UNFORMATTED_VALUE"))
        payload = self._request("GET", "/values:batchGet", params=params)
        value_ranges = payload.get("valueRanges")
        if not isinstance(value_ranges, list):
            return [[] for _ in ranges]

        results: list[list[list[str]]] = []
        for idx in range(len(ranges)):
            if idx >= len(value_ranges) or not isinstance(value_ranges[idx], dict):
                results.append([])
                continue
            raw_rows = value_ranges[idx].get("values")
            if not isinstance(raw_rows, list):
                results.append([])
                continue
            parsed_rows: list[list[str]] = [
                [str(cell) for cell in row] for row in raw_rows if isinstance(row, list)
            ]
            results.append(parsed_rows)
        return results

    def batch_update_values(
        self,
        updates: Sequence[tuple[str, Sequence[Sequence[str]]]],
        *,
        value_input_option: str = "RAW",
    ) -> int:
        """Apply multiple range updates in one values.batchUpdate call using RAW input."""
        if not updates:
            return 0
        data = [
            {"range": range_a1, "values": [list(row) for row in rows]}
            for range_a1, rows in updates
        ]
        payload = self._request(
            "POST",
            "/values:batchUpdate",
            json_body={"valueInputOption": value_input_option, "data": data},
        )
        updated_rows = payload.get("totalUpdatedRows")
        if isinstance(updated_rows, int):
            return updated_rows
        return sum(len(rows) for _, rows in updates)

    def append_values(
        self,
        range_a1: str,
        rows: Sequence[Sequence[str]],
        *,
        value_input_option: str = "RAW",
        batch_size: int = 500,
    ) -> int:
        """Append new rows in minimal batched values.append calls using RAW input."""
        if not rows:
            return 0
        encoded_range = quote(range_a1, safe="")
        total_appended = 0
        for start in range(0, len(rows), max(batch_size, 1)):
            chunk = [list(row) for row in rows[start : start + max(batch_size, 1)]]
            self._request(
                "POST",
                f"/values/{encoded_range}:append",
                params=[
                    ("valueInputOption", value_input_option),
                    ("insertDataOption", "INSERT_ROWS"),
                ],
                json_body={"values": chunk},
            )
            total_appended += len(chunk)
        return total_appended

    def clear_values(self, range_a1: str) -> None:
        """Clear a range before rewriting dynamic-height operational tables."""
        encoded_range = quote(range_a1, safe="")
        self._request("POST", f"/values/{encoded_range}:clear", json_body={})
