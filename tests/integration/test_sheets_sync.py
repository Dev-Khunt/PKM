"""Offline integration tests for Google Sheets batched sync, outbox, and failure recovery."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from pkm.cli.commands import app
from pkm.database.base import Base
from pkm.database.models.operations import SyncJob
from pkm.database.repositories.accounts import AccountRepository
from pkm.database.repositories.conversations import ConversationRepository
from pkm.database.repositories.knowledge import KnowledgeRepository
from pkm.database.repositories.operations import AIUsageRepository
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import (
    CollectionStatus,
    KnowledgeType,
    LearningStatus,
    MessageRole,
    Platform,
    SyncOperation,
    SyncStatus,
)
from pkm.integrations.google_sheets.auth import StaticTokenProvider
from pkm.integrations.google_sheets.client import GoogleSheetsClient, SheetsRetryPolicy
from pkm.integrations.google_sheets.mapper import (
    KNOWLEDGE_BASE_HEADERS,
    KNOWLEDGE_BASE_TAB,
    SYSTEM_STATUS_TAB,
)
from pkm.integrations.google_sheets.sync_service import GoogleSheetsSyncService


def _parse_range(range_a1: str) -> tuple[str, str]:
    tab_part, cell_part = range_a1.split("!", 1)
    if tab_part.startswith("'") and tab_part.endswith("'"):
        tab_name = tab_part[1:-1].replace("''", "'")
    else:
        tab_name = tab_part
    return tab_name, cell_part


class FakeGoogleSheetsServer:
    """In-memory Google Sheets API v4 simulator backed by httpx.MockTransport."""

    def __init__(self, *, initial_tabs: list[str] | None = None) -> None:
        self.tabs: dict[str, list[list[str]]] = {
            name: [] for name in (initial_tabs or ["Sheet1"])
        }
        self.frozen_rows: dict[str, int] = {}
        self.requests: list[tuple[str, str]] = []
        self._fault_hook: Callable[[httpx.Request], httpx.Response | None] | None = None

    def set_fault_hook(
        self, hook: Callable[[httpx.Request], httpx.Response | None] | None
    ) -> None:
        self._fault_hook = hook

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer test-sheets-token"
        path = unquote(request.url.path)
        self.requests.append((request.method, path))

        if self._fault_hook is not None:
            fault = self._fault_hook(request)
            if fault is not None:
                return fault

        if request.method == "GET" and path.endswith("/values:batchGet"):
            ranges = request.url.params.get_list("ranges")
            value_ranges = []
            for rng in ranges:
                tab_name, cell_part = _parse_range(rng)
                grid = self.tabs.get(tab_name, [])
                if cell_part == "A:A":
                    values = [[row[0]] if row else [] for row in grid]
                elif cell_part.startswith("A1:"):
                    values = [list(grid[0])] if grid else []
                else:
                    values = [list(r) for r in grid]
                value_ranges.append({"range": rng, "values": values})
            return httpx.Response(200, json={"valueRanges": value_ranges})

        if request.method == "GET" and "/values" not in path:
            sheets = [{"properties": {"title": title}} for title in self.tabs]
            return httpx.Response(200, json={"sheets": sheets})

        if request.method == "POST" and path.endswith(":batchUpdate") and "/values" not in path:
            body = json.loads(request.content.decode("utf-8"))
            for req in body.get("requests", []):
                add_sheet = req.get("addSheet", {})
                props = add_sheet.get("properties", {})
                title = props["title"]
                self.tabs.setdefault(title, [])
                grid_props = props.get("gridProperties", {})
                if "frozenRowCount" in grid_props:
                    self.frozen_rows[title] = int(grid_props["frozenRowCount"])
            return httpx.Response(200, json={"replies": [{} for _ in body.get("requests", [])]})

        if request.method == "POST" and path.endswith("/values:batchUpdate"):
            body = json.loads(request.content.decode("utf-8"))
            assert body.get("valueInputOption") == "RAW"
            updated_rows = 0
            for item in body.get("data", []):
                tab_name, cell_part = _parse_range(item["range"])
                rows = item["values"]
                grid = self.tabs.setdefault(tab_name, [])
                match = re.match(r"^[A-Z]+(\d+):", cell_part)
                start_row = int(match.group(1)) if match else 1
                for offset, row in enumerate(rows):
                    idx = (start_row - 1) + offset
                    while len(grid) <= idx:
                        grid.append([])
                    grid[idx] = [str(cell) for cell in row]
                    updated_rows += 1
            return httpx.Response(200, json={"totalUpdatedRows": updated_rows})

        if request.method == "POST" and path.endswith(":append"):
            assert request.url.params.get("valueInputOption") == "RAW"
            assert request.url.params.get("insertDataOption") == "INSERT_ROWS"
            match = re.search(r"/values/(.+):append$", path)
            assert match is not None
            tab_name, _ = _parse_range(match.group(1))
            body = json.loads(request.content.decode("utf-8"))
            rows = body.get("values", [])
            grid = self.tabs.setdefault(tab_name, [])
            for row in rows:
                grid.append([str(cell) for cell in row])
            return httpx.Response(200, json={"updates": {"updatedRows": len(rows)}})

        if request.method == "POST" and path.endswith(":clear"):
            match = re.search(r"/values/(.+):clear$", path)
            assert match is not None
            tab_name, _ = _parse_range(match.group(1))
            self.tabs[tab_name] = []
            return httpx.Response(200, json={"clearedRange": match.group(1)})

        return httpx.Response(
            404, json={"error": {"message": f"Unhandled {request.method} {path}"}}
        )


def _make_session_factory(tmp_path: Path) -> tuple[sessionmaker[Session], Any]:
    db_path = tmp_path / "sheets_sync_test.db"
    engine = create_db_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    return create_session_factory(engine), engine


def _seed_knowledge_items(session_factory: sessionmaker[Session]) -> tuple[str, str]:
    with session_factory() as session:
        acc_repo = AccountRepository(session)
        conv_repo = ConversationRepository(session)
        know_repo = KnowledgeRepository(session)
        ai_repo = AIUsageRepository(session)

        acc_a = acc_repo.upsert(
            account_key="account_a",
            platform=Platform.CHATGPT,
            display_name="ChatGPT Account A",
        )
        acc_b = acc_repo.upsert(
            account_key="account_b",
            platform=Platform.CHATGPT,
            display_name="ChatGPT Account B",
        )
        conv_1, _ = conv_repo.upsert_conversation(
            account_id=acc_a.id,
            source_conversation_id="conv-1",
            title="Postgres Indexing",
            content_hash="h1",
            collection_status=CollectionStatus.COLLECTED,
        )
        conv_2, _ = conv_repo.upsert_conversation(
            account_id=acc_b.id,
            source_conversation_id="conv-2",
            title="Index Tuning Follow-up",
            content_hash="h2",
            collection_status=CollectionStatus.COLLECTED,
        )

        item_1 = know_repo.create_item(
            title="PostgreSQL B-Tree vs GIN Indexes",
            category="Programming & Software Engineering",
            subcategory="Databases",
            knowledge_type=KnowledgeType.COMPARISON,
            summary="Use B-Tree for equality/range queries and GIN for JSONB/full-text.",
            detailed_explanation="B-Tree supports <, <=, =, >=, >. GIN handles composite values.",
            key_takeaways=["B-Tree is default", "GIN speeds up JSONB containment"],
            practical_applications=["Index JSONB columns with jsonb_path_ops"],
            learning_status=LearningStatus.PRACTICED,
            confidence=0.91,
            content_hash="kh_1",
            schema_version="1.0",
            prompt_version="extract_v1",
            model_used="groq/openai/gpt-oss-120b",
        )
        know_repo.link_source(
            knowledge_item_id=item_1.id,
            conversation_id=conv_1.id,
            source_role=MessageRole.ASSISTANT,
        )
        know_repo.link_source(
            knowledge_item_id=item_1.id,
            conversation_id=conv_2.id,
            source_role=MessageRole.ASSISTANT,
        )
        know_repo.enqueue_sync_job(entity_id=item_1.id, operation=SyncOperation.UPSERT)

        item_2 = know_repo.create_item(
            title="=Formula-Like Title",
            category="Security & Privacy",
            subcategory=None,
            knowledge_type=KnowledgeType.PROCEDURE,
            summary="Sanitize leading formula characters.",
            detailed_explanation="Prefix dangerous spreadsheet characters before writing.",
            key_takeaways=["Escape =, +, -, @"],
            practical_applications=["Protect CSV and Sheets exports"],
            learning_status=LearningStatus.UNDERSTOOD,
            confidence=0.85,
            content_hash="kh_2",
            schema_version="1.0",
            prompt_version="extract_v1",
            model_used="openrouter/z-ai/glm-5.3:free",
        )
        know_repo.link_source(
            knowledge_item_id=item_2.id,
            conversation_id=conv_2.id,
            source_role=MessageRole.ASSISTANT,
        )
        know_repo.enqueue_sync_job(entity_id=item_2.id, operation=SyncOperation.UPSERT)

        ai_repo.record(
            provider="groq",
            model="openai/gpt-oss-120b",
            operation="extract_knowledge",
            input_tokens=1_200,
            output_tokens=450,
        )
        session.commit()
        return item_1.id, item_2.id


def test_initial_sync_creates_tabs_writes_headers_appends_and_updates_in_place(
    tmp_path: Path,
) -> None:
    session_factory, engine = _make_session_factory(tmp_path)
    try:
        item_1_id, item_2_id = _seed_knowledge_items(session_factory)
        server = FakeGoogleSheetsServer(initial_tabs=["Sheet1"])

        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_001",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            sleep=lambda _: None,
        ) as client:
            service = GoogleSheetsSyncService(
                session_factory=session_factory,
                client=client,
                timezone_name="Asia/Kolkata",
            )
            summary = service.sync_pending_jobs(limit=100)

        assert summary.enabled is True
        assert summary.jobs_claimed == 2
        assert summary.jobs_succeeded == 2
        assert summary.jobs_failed == 0
        assert summary.rows_updated == 0
        assert summary.rows_appended == 2
        assert summary.status_tab_updated is True
        assert not summary.has_failures

        # Verify tabs created with frozen headers.
        assert KNOWLEDGE_BASE_TAB in server.tabs
        assert SYSTEM_STATUS_TAB in server.tabs
        assert server.frozen_rows[KNOWLEDGE_BASE_TAB] == 1
        assert server.frozen_rows[SYSTEM_STATUS_TAB] == 1

        kb_rows = server.tabs[KNOWLEDGE_BASE_TAB]
        assert len(kb_rows) == 3  # 1 header + 2 data rows
        assert kb_rows[0] == list(KNOWLEDGE_BASE_HEADERS)
        assert kb_rows[1][0] == item_1_id
        assert kb_rows[1][13] == "account_a, account_b"
        assert kb_rows[1][14] == "Index Tuning Follow-up; Postgres Indexing"
        assert kb_rows[2][0] == item_2_id
        assert kb_rows[2][3] == "'=Formula-Like Title"

        # Verify System Status tab rendered metrics and both accounts.
        status_rows = server.tabs[SYSTEM_STATUS_TAB]
        flat_status = "\n".join(" | ".join(r) for r in status_rows)
        assert "Active Knowledge Items | 2" in flat_status
        assert "groq: 1,650" in flat_status
        assert "account_a | chatgpt | yes | 1" in flat_status
        assert "account_b | chatgpt | yes | 1" in flat_status

        # Enrich item_1 in SQLite and re-sync -> should update row 2 in-place (no duplicate!).
        with session_factory() as session:
            repo = KnowledgeRepository(session)
            item_1 = repo.get_by_id(item_1_id)
            assert item_1 is not None
            repo.update_item(
                item_1,
                title="PostgreSQL B-Tree vs GIN Indexes (Enriched)",
                category=item_1.category,
                subcategory=item_1.subcategory,
                knowledge_type=KnowledgeType.COMPARISON,
                summary="Updated summary with partial index details.",
                detailed_explanation=item_1.detailed_explanation,
                key_takeaways=["B-Tree is default", "GIN speeds up JSONB", "Use partial indexes"],
                practical_applications=item_1.practical_applications,
                learning_status=LearningStatus.MASTERED,
                confidence=0.96,
                content_hash="kh_1_v2",
                schema_version="1.0",
                prompt_version="merge_v1",
                model_used="groq/openai/gpt-oss-120b",
            )
            repo.enqueue_sync_job(entity_id=item_1_id, operation=SyncOperation.UPSERT)
            session.commit()

        server.requests.clear()
        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_001",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            sleep=lambda _: None,
        ) as client:
            service = GoogleSheetsSyncService(
                session_factory=session_factory,
                client=client,
                timezone_name="Asia/Kolkata",
            )
            update_summary = service.sync_pending_jobs(limit=100)

        assert update_summary.jobs_claimed == 1
        assert update_summary.jobs_succeeded == 1
        assert update_summary.rows_updated == 1
        assert update_summary.rows_appended == 0
        assert not any(path.endswith(":append") for _, path in server.requests)
        assert len(server.tabs[KNOWLEDGE_BASE_TAB]) == 3
        assert server.tabs[KNOWLEDGE_BASE_TAB][1][3] == (
            "PostgreSQL B-Tree vs GIN Indexes (Enriched)"
        )
        assert server.tabs[KNOWLEDGE_BASE_TAB][1][11] == "mastered"

        # Idle run (0 pending jobs) should skip scanning Knowledge Base!A:A.
        server.requests.clear()
        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_001",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            sleep=lambda _: None,
        ) as client:
            service = GoogleSheetsSyncService(
                session_factory=session_factory,
                client=client,
                timezone_name="Asia/Kolkata",
            )
            idle_summary = service.sync_pending_jobs(limit=100)

        assert idle_summary.jobs_claimed == 0
        assert idle_summary.status_tab_updated is True
        assert not any(path.endswith("/values:batchGet") for _, path in server.requests)
        assert len(server.requests) == 3  # 1 metadata GET + 1 clear + 1 status batchUpdate
    finally:
        engine.dispose()


def test_transient_retry_then_outage_recovery_with_retry_failed_and_secret_scrubbing(
    tmp_path: Path,
) -> None:
    session_factory, engine = _make_session_factory(tmp_path)
    try:
        item_1_id, _ = _seed_knowledge_items(session_factory)
        server = FakeGoogleSheetsServer(initial_tabs=[KNOWLEDGE_BASE_TAB, SYSTEM_STATUS_TAB])

        # 1. Persistent outage during append (503 leaking an OAuth token in body) -> fails jobs.
        def outage_hook(request: httpx.Request) -> httpx.Response | None:
            if request.url.path.endswith(":append"):
                return httpx.Response(
                    503,
                    json={
                        "error": {
                            "message": (
                                "Backend unavailable for "
                                "ya29.a0AfH6SMFakeLeakedToken987654321"
                            )
                        }
                    },
                )
            return None

        server.set_fault_hook(outage_hook)
        sleeps: list[float] = []
        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_outage",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            retry_policy=SheetsRetryPolicy(max_retries=2, base_delay_seconds=0.5, jitter_ratio=0.0),
            sleep=sleeps.append,
        ) as client:
            service = GoogleSheetsSyncService(session_factory=session_factory, client=client)
            failed_summary = service.sync_pending_jobs(limit=100)

        assert failed_summary.jobs_claimed == 2
        assert failed_summary.jobs_succeeded == 0
        assert failed_summary.jobs_failed == 2
        assert failed_summary.status_tab_updated is False
        assert len(sleeps) == 2  # Retried twice before failing

        with session_factory() as session:
            jobs = list(session.scalars(select(SyncJob).order_by(SyncJob.created_at.asc())))
            assert len(jobs) == 2
            assert all(job.status == SyncStatus.FAILED.value for job in jobs)
            assert all(job.attempt_count == 1 for job in jobs)
            # Confirm OAuth token was scrubbed from persisted last_error!
            assert all(job.last_error and "ya29." not in job.last_error for job in jobs)
            assert all(job.last_error and "[REDACTED]" in job.last_error for job in jobs)

            # Enqueue an additional pending job for item_1 to test duplicate-job collapsing!
            KnowledgeRepository(session).enqueue_sync_job(
                entity_id=item_1_id, operation=SyncOperation.UPSERT
            )
            session.commit()

        # 2. Recover with a single transient 429 before succeeding, using retry_failed=True.
        transient_fired = {"count": 0}

        def single_429_hook(request: httpx.Request) -> httpx.Response | None:
            if request.url.path.endswith(":append") and transient_fired["count"] == 0:
                transient_fired["count"] += 1
                return httpx.Response(
                    429,
                    headers={"Retry-After": "1"},
                    json={"error": {"message": "Rate limit exceeded"}},
                )
            return None

        server.set_fault_hook(single_429_hook)
        recovery_sleeps: list[float] = []
        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_outage",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            retry_policy=SheetsRetryPolicy(max_retries=2, base_delay_seconds=0.5, jitter_ratio=0.0),
            sleep=recovery_sleeps.append,
        ) as client:
            service = GoogleSheetsSyncService(session_factory=session_factory, client=client)
            recovered = service.sync_pending_jobs(limit=100, retry_failed=True)

        # 3 total jobs (2 failed + 1 pending), collapsed into 2 unique knowledge rows!
        assert recovered.jobs_claimed == 3
        assert recovered.jobs_succeeded == 3
        assert recovered.jobs_failed == 0
        assert recovered.rows_appended == 2
        assert recovered.status_tab_updated is True
        assert recovery_sleeps == [1.0]  # Honored Retry-After: 1
        assert len(server.tabs[KNOWLEDGE_BASE_TAB]) == 3  # Header + 2 unique rows, zero duplicates

        with session_factory() as session:
            jobs = list(session.scalars(select(SyncJob)))
            assert all(job.status == SyncStatus.SUCCEEDED.value for job in jobs)
            assert all(job.last_error is None for job in jobs)
    finally:
        engine.dispose()


def test_partial_outage_commits_updates_and_preserves_failed_appends_idempotently(
    tmp_path: Path,
) -> None:
    session_factory, engine = _make_session_factory(tmp_path)
    try:
        item_1_id, item_2_id = _seed_knowledge_items(session_factory)
        # Pre-populate item_1 in the remote sheet so item_1 is an UPDATE and item_2 is an APPEND.
        server = FakeGoogleSheetsServer(initial_tabs=[KNOWLEDGE_BASE_TAB, SYSTEM_STATUS_TAB])
        server.tabs[KNOWLEDGE_BASE_TAB] = [
            list(KNOWLEDGE_BASE_HEADERS),
            [item_1_id] + ["old"] * 16,
        ]

        # Simulate HTTP 500 on append after in-place batchUpdate succeeded.
        def fail_append_hook(request: httpx.Request) -> httpx.Response | None:
            if request.url.path.endswith(":append"):
                return httpx.Response(500, json={"error": {"message": "Internal error"}})
            return None

        server.set_fault_hook(fail_append_hook)
        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_partial",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            retry_policy=SheetsRetryPolicy(max_retries=0),
            sleep=lambda _: None,
        ) as client:
            service = GoogleSheetsSyncService(session_factory=session_factory, client=client)
            partial = service.sync_pending_jobs(limit=100)

        assert partial.rows_updated == 1
        assert partial.rows_appended == 0
        assert partial.jobs_succeeded == 1
        assert partial.jobs_failed == 1

        with session_factory() as session:
            jobs_by_entity = {
                job.entity_id: job for job in session.scalars(select(SyncJob))
            }
            assert jobs_by_entity[item_1_id].status == SyncStatus.SUCCEEDED.value
            assert jobs_by_entity[item_2_id].status == SyncStatus.FAILED.value

        # Now simulate that item_2 HAD already landed remotely before a timeout:
        # retrying with retry_failed=True reads A:A and updates in-place with zero duplicates!
        server.set_fault_hook(None)
        server.tabs[KNOWLEDGE_BASE_TAB].append([item_2_id] + ["stale"] * 16)
        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_partial",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            sleep=lambda _: None,
        ) as client:
            service = GoogleSheetsSyncService(session_factory=session_factory, client=client)
            retry_summary = service.sync_pending_jobs(limit=100, retry_failed=True)

        assert retry_summary.jobs_claimed == 1
        assert retry_summary.jobs_succeeded == 1
        assert retry_summary.rows_updated == 1
        assert retry_summary.rows_appended == 0
        assert len(server.tabs[KNOWLEDGE_BASE_TAB]) == 3
        assert server.tabs[KNOWLEDGE_BASE_TAB][2][3] == "'=Formula-Like Title"
    finally:
        engine.dispose()


def test_auth_403_does_not_retry_and_marks_jobs_failed(tmp_path: Path) -> None:
    session_factory, engine = _make_session_factory(tmp_path)
    try:
        _seed_knowledge_items(session_factory)
        server = FakeGoogleSheetsServer()
        server.set_fault_hook(
            lambda _req: httpx.Response(
                403, json={"error": {"message": "The caller does not have permission"}}
            )
        )
        sleeps: list[float] = []
        with GoogleSheetsClient(
            spreadsheet_id="test_sheet_403",
            token_provider=StaticTokenProvider(),
            transport=server.transport(),
            retry_policy=SheetsRetryPolicy(max_retries=3),
            sleep=sleeps.append,
        ) as client:
            service = GoogleSheetsSyncService(session_factory=session_factory, client=client)
            summary = service.sync_pending_jobs(limit=100)

        assert sleeps == []  # 403 must NOT retry
        assert summary.jobs_failed == 2
        assert summary.error_message is not None
        assert "Editor" in summary.error_message
    finally:
        engine.dispose()


def test_cli_sync_sheets_help_and_disabled_and_missing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    help_result = runner.invoke(app, ["sync", "sheets", "--help"])
    assert help_result.exit_code == 0
    assert "--retry-failed" in help_result.output
    assert "--limit" in help_result.output

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'cli_sheets.db'}")
    monkeypatch.setenv("GOOGLE_SHEETS_ENABLED", "false")
    disabled_result = runner.invoke(app, ["sync", "sheets"])
    assert disabled_result.exit_code == 0
    assert "disabled" in disabled_result.output.lower()

    monkeypatch.setenv("GOOGLE_SHEETS_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_SHEETS_SPREADSHEET_ID", "")
    missing_id_result = runner.invoke(app, ["sync", "sheets"])
    assert missing_id_result.exit_code == 1
    assert "GOOGLE_SHEETS_SPREADSHEET_ID" in missing_id_result.output
