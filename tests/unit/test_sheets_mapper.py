"""Unit tests for Google Sheets row mapping, sanitization, status rows, and auth checks."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pkm.config.logging import mask_secrets
from pkm.database.repositories.accounts import AccountCollectionOverview
from pkm.domain.exceptions import SheetsAuthError
from pkm.integrations.google_sheets.auth import ServiceAccountTokenProvider
from pkm.integrations.google_sheets.mapper import (
    KNOWLEDGE_BASE_HEADERS,
    MAX_CELL_CHARS,
    KnowledgeSheetRecord,
    SystemStatusSnapshot,
    build_system_status_rows,
    format_bullet_list,
    format_timestamp_for_sheet,
    map_knowledge_record_to_row,
    quote_sheet_range,
    sanitize_sheet_cell,
)


def test_knowledge_base_headers_match_spec_exact_17_columns() -> None:
    assert len(KNOWLEDGE_BASE_HEADERS) == 17
    assert KNOWLEDGE_BASE_HEADERS == (
        "Knowledge ID",
        "Date Captured",
        "Last Updated",
        "Topic",
        "Category",
        "Subcategory",
        "Knowledge Type",
        "Summary",
        "Detailed Explanation",
        "Key Takeaways",
        "Practical Applications",
        "Learning Status",
        "Confidence",
        "Source Account(s)",
        "Source Conversation(s)",
        "Related Topics",
        "Schema Version",
    )


def test_sanitize_sheet_cell_neutralizes_formula_injection_and_clamps_length() -> None:
    assert sanitize_sheet_cell("=SUM(A1:A10)") == "'=SUM(A1:A10)"
    assert sanitize_sheet_cell("+1+1") == "'+1+1"
    assert sanitize_sheet_cell("-2+3") == "'-2+3"
    assert sanitize_sheet_cell("@IMPORTXML('http://evil')") == "'@IMPORTXML('http://evil')"
    assert sanitize_sheet_cell("\t=1+1") == "'\t=1+1"
    assert sanitize_sheet_cell("  =HYPERLINK(\"http://x\")") == "'  =HYPERLINK(\"http://x\")"
    assert sanitize_sheet_cell("Normal note\r\nline 2\x00") == "Normal note\nline 2"
    assert sanitize_sheet_cell("\u2022 Bullet item") == "\u2022 Bullet item"

    oversized = "=" + ("A" * (MAX_CELL_CHARS + 500))
    clamped = sanitize_sheet_cell(oversized)
    assert clamped.startswith("'=")
    assert len(clamped) <= MAX_CELL_CHARS
    assert clamped.endswith("...[truncated]")


def test_format_timestamp_converts_utc_to_asia_kolkata() -> None:
    dt = datetime(2026, 12, 23, 9, 15, 30, tzinfo=UTC)
    assert format_timestamp_for_sheet(dt, "Asia/Kolkata") == "2026-12-23 14:45:30"
    assert format_timestamp_for_sheet(None, "Asia/Kolkata") == ""


def test_map_knowledge_record_to_row_produces_17_sanitized_columns() -> None:
    record = KnowledgeSheetRecord(
        id="know_001",
        first_captured_at=datetime(2026, 12, 20, 4, 30, 0, tzinfo=UTC),
        last_updated_at=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
        title="SQLite WAL Mode",
        category="Programming & Software Engineering",
        subcategory="Databases",
        knowledge_type="concept",
        summary="=WAL allows concurrent reads and writes.",
        detailed_explanation="Write-Ahead Logging appends changes to a WAL file before checkpoint.",
        key_takeaways=("Enable journal_mode=WAL", "Set busy_timeout=5000"),
        practical_applications=("Use for local-first Python tools",),
        learning_status="practiced",
        confidence=0.923,
        source_accounts=("account_a", "account_b"),
        source_conversations=("SQLite Concurrency", "DB Hardening"),
        related_topics=(),
        schema_version="1.0",
    )

    row = map_knowledge_record_to_row(record, timezone_name="Asia/Kolkata")
    assert len(row) == 17
    assert row[0] == "know_001"
    assert row[1] == "2026-12-20 10:00:00"
    assert row[2] == "2026-12-23 11:30:00"
    assert row[3] == "SQLite WAL Mode"
    assert row[4] == "Programming & Software Engineering"
    assert row[5] == "Databases"
    assert row[6] == "concept"
    assert row[7] == "'=WAL allows concurrent reads and writes."
    assert row[9] == "\u2022 Enable journal_mode=WAL\n\u2022 Set busy_timeout=5000"
    assert row[10] == "\u2022 Use for local-first Python tools"
    assert row[11] == "practiced"
    assert row[12] == "0.92"
    assert row[13] == "account_a, account_b"
    assert row[14] == "SQLite Concurrency; DB Hardening"
    assert row[15] == ""
    assert row[16] == "1.0"


def test_format_bullet_list_and_quote_sheet_range() -> None:
    assert format_bullet_list(["  First ", "", "Second"]) == "\u2022 First\n\u2022 Second"
    assert format_bullet_list([]) == ""
    assert quote_sheet_range("Knowledge Base", "A1:Q1") == "'Knowledge Base'!A1:Q1"
    assert quote_sheet_range("Dev's Notes", "A:A") == "'Dev''s Notes'!A:A"


def test_build_system_status_rows_formats_metrics_and_accounts() -> None:
    snapshot = SystemStatusSnapshot(
        synced_at=datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC),
        timezone_name="Asia/Kolkata",
        total_active_knowledge_items=42,
        last_sync_status="succeeded",
        last_sync_updated_rows=2,
        last_sync_appended_rows=3,
        last_sync_failed_jobs=0,
        processing_job_counts={"pending": 1, "deferred": 2, "failed": 0},
        sync_job_counts={"pending": 0, "failed": 0, "succeeded": 42},
        daily_tokens_by_provider={"groq": 12_500, "openrouter": 3_200},
        accounts=(
            AccountCollectionOverview(
                account_key="account_a",
                platform="chatgpt",
                display_name="ChatGPT Account A",
                enabled=True,
                conversation_count=10,
                last_collected_at=datetime(2026, 12, 23, 7, 30, 0, tzinfo=UTC),
                last_collection_status="collected",
            ),
        ),
        last_daily_run_status="succeeded",
        last_daily_run_at=datetime(2026, 12, 22, 20, 30, 0, tzinfo=UTC),
    )

    rows = build_system_status_rows(snapshot)
    assert rows[0][:2] == ["Metric", "Value"]
    metric_map = {row[0]: row[1] for row in rows[:8]}
    assert metric_map["Last Sheets Sync"] == "2026-12-23 13:30:00"
    assert metric_map["Active Knowledge Items"] == "42"
    assert metric_map["Daily AI Tokens (UTC Day)"] == "groq: 12,500, openrouter: 3,200"
    assert "succeeded (2026-12-23 02:00:00)" == metric_map["Last Daily Run"]
    assert rows[-1] == [
        "account_a",
        "chatgpt",
        "yes",
        "10",
        "2026-12-23 13:00:00",
        "collected",
    ]


def test_service_account_token_provider_validates_file_and_warns_on_open_perms(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = tmp_path / "does-not-exist.json"
    with pytest.raises(SheetsAuthError) as missing_exc:
        ServiceAccountTokenProvider(missing)
    assert missing_exc.value.error_code == "missing_credentials"

    bad_json = tmp_path / "service-account.json"
    bad_json.write_text('{"type": "service_account", "private_key": "invalid"}', encoding="utf-8")
    if os.name == "posix":
        os.chmod(bad_json, 0o644)

    with caplog.at_level(logging.WARNING), pytest.raises(SheetsAuthError) as bad_exc:
        ServiceAccountTokenProvider(bad_json)
    assert bad_exc.value.error_code == "invalid_credentials"
    if os.name == "posix":
        assert "chmod 600" in caplog.text


def test_mask_secrets_redacts_google_oauth_tokens() -> None:
    raw = "Failed calling Google API with token ya29.a0AfH6SMBx9ExampleSecretToken1234567890"
    masked = mask_secrets(raw)
    assert "ya29." not in masked
    assert "[REDACTED]" in masked
