"""Transactional outbox sync service from SQLite to Google Sheets."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from pkm.config.logging import mask_secrets
from pkm.config.settings import Settings
from pkm.database.repositories.accounts import AccountRepository
from pkm.database.repositories.knowledge import KnowledgeRepository
from pkm.database.repositories.operations import AIUsageRepository, JobRepository, RunRepository
from pkm.domain.enums import SyncOperation
from pkm.domain.exceptions import SheetsAuthError, SheetsSyncError
from pkm.integrations.google_sheets.auth import ServiceAccountTokenProvider
from pkm.integrations.google_sheets.client import GoogleSheetsClient
from pkm.integrations.google_sheets.mapper import (
    KNOWLEDGE_BASE_HEADERS,
    KNOWLEDGE_BASE_TAB,
    SYSTEM_STATUS_TAB,
    KnowledgeSheetRecord,
    SystemStatusSnapshot,
    build_system_status_rows,
    map_knowledge_record_to_row,
    quote_sheet_range,
)
from pkm.utils.dates import utc_now

logger = logging.getLogger(__name__)

_KNOWLEDGE_LAST_COL = "Q"
_STATUS_LAST_COL = "F"


@dataclass(frozen=True, slots=True)
class SheetsSyncSummary:
    """Outcome summary of a Google Sheets outbox sync batch."""

    enabled: bool
    jobs_claimed: int = 0
    jobs_succeeded: int = 0
    jobs_failed: int = 0
    rows_updated: int = 0
    rows_appended: int = 0
    status_tab_updated: bool = False
    error_message: str | None = None

    @property
    def has_failures(self) -> bool:
        """Return True when any sync job failed or a fatal sync error occurred."""
        return self.jobs_failed > 0 or self.error_message is not None


@dataclass(frozen=True, slots=True)
class _EntitySyncWork:
    """Deduplicated sync unit aggregating one or more outbox jobs for a single KnowledgeItem."""

    entity_id: str
    job_ids: tuple[str, ...]
    operation: SyncOperation
    record: KnowledgeSheetRecord


def create_google_sheets_client(settings: Settings) -> GoogleSheetsClient:
    """Construct a configured GoogleSheetsClient from validated application settings."""
    spreadsheet_id = (settings.google_sheets_spreadsheet_id or "").strip()
    if not spreadsheet_id:
        raise SheetsAuthError(
            "GOOGLE_SHEETS_SPREADSHEET_ID is not configured in environment/.env.",
            error_code="missing_spreadsheet_id",
        )
    token_provider = ServiceAccountTokenProvider(settings.google_application_credentials)
    try:
        return GoogleSheetsClient(
            spreadsheet_id=spreadsheet_id,
            token_provider=token_provider,
        )
    except Exception:
        token_provider.close()
        raise


class GoogleSheetsSyncService:
    """Batched, idempotent transactional outbox synchronizer for Google Sheets."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        client: GoogleSheetsClient,
        timezone_name: str = "Asia/Kolkata",
        knowledge_tab: str = KNOWLEDGE_BASE_TAB,
        status_tab: str = SYSTEM_STATUS_TAB,
        target: str = "google_sheets",
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._timezone_name = timezone_name
        self._knowledge_tab = knowledge_tab
        self._status_tab = status_tab
        self._target = target

    def sync_pending_jobs(
        self,
        *,
        limit: int = 100,
        retry_failed: bool = False,
        update_status_tab: bool = True,
    ) -> SheetsSyncSummary:
        """Sync pending (and optionally failed) outbox jobs to Google Sheets."""
        work_items, immediate_failures, claimed_count = self._load_sync_batch(
            limit=limit, retry_failed=retry_failed
        )

        succeeded_job_ids: set[str] = set()
        failed_job_errors: dict[str, str] = dict(immediate_failures)
        rows_updated = 0
        rows_appended = 0
        fatal_error: str | None = None

        # Phase B: Pure Google Sheets network I/O outside any SQLite transaction/lock.
        if work_items or update_status_tab:
            try:
                created_tabs = self._client.ensure_sheets_exist(
                    [self._knowledge_tab, self._status_tab]
                )
                header_range = quote_sheet_range(
                    self._knowledge_tab, f"A1:{_KNOWLEDGE_LAST_COL}1"
                )
                expected_headers = list(KNOWLEDGE_BASE_HEADERS)

                if not work_items:
                    # Idle sync optimization: avoid scanning Knowledge Base!A:A when no jobs wait.
                    if self._knowledge_tab in created_tabs:
                        self._client.batch_update_values([(header_range, [expected_headers])])
                else:
                    id_col_range = quote_sheet_range(self._knowledge_tab, "A:A")
                    header_rows, id_col_rows = self._client.batch_get_values(
                        [header_range, id_col_range]
                    )

                    existing_header = header_rows[0] if header_rows else []
                    header_needs_write = existing_header != expected_headers

                    row_index_by_id: dict[str, int] = {}
                    for row_num, row_values in enumerate(id_col_rows, start=1):
                        if row_num == 1 or not row_values:
                            continue
                        item_id = row_values[0].strip()
                        if item_id and item_id not in row_index_by_id:
                            row_index_by_id[item_id] = row_num

                    batch_updates: list[tuple[str, list[list[str]]]] = []
                    if header_needs_write:
                        batch_updates.append((header_range, [expected_headers]))

                    updated_works: list[_EntitySyncWork] = []
                    append_works: list[_EntitySyncWork] = []
                    append_rows: list[list[str]] = []
                    noop_job_ids: list[str] = []

                    for work in work_items:
                        existing_row = row_index_by_id.get(work.entity_id)
                        if work.operation == SyncOperation.ARCHIVE and existing_row is None:
                            noop_job_ids.extend(work.job_ids)
                            continue

                        mapped_row = map_knowledge_record_to_row(
                            work.record, timezone_name=self._timezone_name
                        )
                        if existing_row is not None:
                            row_range = quote_sheet_range(
                                self._knowledge_tab,
                                f"A{existing_row}:{_KNOWLEDGE_LAST_COL}{existing_row}",
                            )
                            batch_updates.append((row_range, [mapped_row]))
                            updated_works.append(work)
                        else:
                            append_works.append(work)
                            append_rows.append(mapped_row)

                    # Write header + all in-place updates in a single batched API call first,
                    # guaranteeing row 1 holds headers before any rows are appended.
                    if batch_updates:
                        self._client.batch_update_values(batch_updates)
                        rows_updated = len(updated_works)
                        for work in updated_works:
                            succeeded_job_ids.update(work.job_ids)

                    succeeded_job_ids.update(noop_job_ids)

                    if append_rows:
                        append_range = quote_sheet_range(
                            self._knowledge_tab, f"A:{_KNOWLEDGE_LAST_COL}"
                        )
                        chunk_size = 500
                        for start in range(0, len(append_rows), chunk_size):
                            chunk_rows = append_rows[start : start + chunk_size]
                            chunk_works = append_works[start : start + chunk_size]
                            try:
                                self._client.append_values(
                                    append_range, chunk_rows, batch_size=chunk_size
                                )
                            except SheetsSyncError as exc:
                                err_msg = mask_secrets(str(exc))
                                fatal_error = err_msg
                                for remaining_work in append_works[start:]:
                                    for job_id in remaining_work.job_ids:
                                        failed_job_errors[job_id] = err_msg
                                break
                            rows_appended += len(chunk_works)
                            for work in chunk_works:
                                succeeded_job_ids.update(work.job_ids)

            except SheetsSyncError as exc:
                err_msg = mask_secrets(str(exc))
                fatal_error = err_msg
                logger.error("Google Sheets sync failed: %s", err_msg)
                for work in work_items:
                    for job_id in work.job_ids:
                        if job_id not in succeeded_job_ids:
                            failed_job_errors[job_id] = err_msg

        # Phase C: Short atomic SQLite write committing confirmed outcomes + reading status metrics.
        status_snapshot = self._commit_outcomes_and_load_status(
            succeeded_job_ids=succeeded_job_ids,
            failed_job_errors=failed_job_errors,
            rows_updated=rows_updated,
            rows_appended=rows_appended,
            fatal_error=fatal_error,
        )

        # Phase D: Refresh System Status tab (outside DB lock) when no fatal API outage occurred.
        status_tab_updated = False
        if update_status_tab and fatal_error is None:
            try:
                status_rows = build_system_status_rows(status_snapshot)
                clear_range = quote_sheet_range(self._status_tab, f"A:{_STATUS_LAST_COL}")
                write_range = quote_sheet_range(
                    self._status_tab, f"A1:{_STATUS_LAST_COL}{len(status_rows)}"
                )
                self._client.clear_values(clear_range)
                self._client.batch_update_values([(write_range, status_rows)])
                status_tab_updated = True
            except SheetsSyncError as exc:
                err_msg = mask_secrets(str(exc))
                fatal_error = f"System Status update failed: {err_msg}"
                logger.warning("Failed to refresh Google Sheets System Status tab: %s", err_msg)

        return SheetsSyncSummary(
            enabled=True,
            jobs_claimed=claimed_count,
            jobs_succeeded=len(succeeded_job_ids),
            jobs_failed=len(failed_job_errors),
            rows_updated=rows_updated,
            rows_appended=rows_appended,
            status_tab_updated=status_tab_updated,
            error_message=fatal_error,
        )

    def _load_sync_batch(
        self, *, limit: int, retry_failed: bool
    ) -> tuple[list[_EntitySyncWork], dict[str, str], int]:
        """Load pending/failed sync jobs and their knowledge items in batched read queries."""
        with self._session_factory() as session:
            repo = KnowledgeRepository(session)
            jobs = repo.list_retryable_sync_jobs(
                target=self._target, include_failed=retry_failed, limit=limit
            )
            if not jobs:
                return [], {}, 0

            immediate_failures: dict[str, str] = {}
            job_ids_by_entity: dict[str, list[str]] = {}
            operation_by_entity: dict[str, SyncOperation] = {}
            entity_order: list[str] = []

            for job in jobs:
                if job.entity_type != "knowledge_item":
                    immediate_failures[job.id] = (
                        f"Unsupported sync entity_type: {job.entity_type!r}"
                    )
                    continue
                try:
                    op = SyncOperation(job.operation)
                except ValueError:
                    immediate_failures[job.id] = f"Unsupported sync operation: {job.operation!r}"
                    continue

                if job.entity_id not in job_ids_by_entity:
                    entity_order.append(job.entity_id)
                    job_ids_by_entity[job.entity_id] = []
                job_ids_by_entity[job.entity_id].append(job.id)
                # Latest job in chronological order determines desired operation.
                operation_by_entity[job.entity_id] = op

            items_by_id = repo.get_items_by_ids(entity_order)
            provenance_by_id = repo.get_provenance_map(list(items_by_id.keys()))

            work_items: list[_EntitySyncWork] = []
            for entity_id in entity_order:
                item = items_by_id.get(entity_id)
                if item is None:
                    for job_id in job_ids_by_entity[entity_id]:
                        immediate_failures[job_id] = (
                            f"Knowledge item {entity_id!r} not found in local database."
                        )
                    continue

                provenance = provenance_by_id.get(entity_id)
                record = KnowledgeSheetRecord(
                    id=item.id,
                    first_captured_at=item.first_captured_at,
                    last_updated_at=item.last_updated_at,
                    title=item.title,
                    category=item.category,
                    subcategory=item.subcategory,
                    knowledge_type=item.knowledge_type,
                    summary=item.summary,
                    detailed_explanation=item.detailed_explanation,
                    key_takeaways=tuple(item.key_takeaways),
                    practical_applications=tuple(item.practical_applications),
                    learning_status=item.learning_status,
                    confidence=float(item.confidence),
                    source_accounts=provenance.account_keys if provenance else (),
                    source_conversations=provenance.conversations if provenance else (),
                    related_topics=(),
                    schema_version=item.schema_version,
                    is_archived=item.is_archived,
                )
                work_items.append(
                    _EntitySyncWork(
                        entity_id=entity_id,
                        job_ids=tuple(job_ids_by_entity[entity_id]),
                        operation=operation_by_entity[entity_id],
                        record=record,
                    )
                )

            return work_items, immediate_failures, len(jobs)

    def _commit_outcomes_and_load_status(
        self,
        *,
        succeeded_job_ids: set[str],
        failed_job_errors: dict[str, str],
        rows_updated: int,
        rows_appended: int,
        fatal_error: str | None,
    ) -> SystemStatusSnapshot:
        """Atomically persist sync job outcomes and gather fresh System Status metrics."""
        with self._session_factory() as session:
            knowledge_repo = KnowledgeRepository(session)
            all_ids = sorted(succeeded_job_ids | set(failed_job_errors.keys()))
            if all_ids:
                jobs_by_id = knowledge_repo.get_sync_jobs_by_ids(all_ids)
                for job_id in sorted(succeeded_job_ids):
                    job = jobs_by_id.get(job_id)
                    if job is not None:
                        knowledge_repo.mark_sync_job_succeeded(job)
                for job_id, error_msg in failed_job_errors.items():
                    job = jobs_by_id.get(job_id)
                    if job is not None:
                        knowledge_repo.mark_sync_job_failed(job, error=error_msg)
                session.commit()

            job_repo = JobRepository(session)
            ai_repo = AIUsageRepository(session)
            account_repo = AccountRepository(session)
            run_repo = RunRepository(session)

            latest_run = run_repo.get_latest()
            if fatal_error is not None:
                outcome = "partial" if (rows_updated + rows_appended) > 0 else "failed"
            elif failed_job_errors:
                outcome = "partial" if (rows_updated + rows_appended) > 0 else "failed"
            else:
                outcome = "succeeded"

            return SystemStatusSnapshot(
                synced_at=utc_now(),
                timezone_name=self._timezone_name,
                total_active_knowledge_items=knowledge_repo.count_active_items(),
                last_sync_status=outcome,
                last_sync_updated_rows=rows_updated,
                last_sync_appended_rows=rows_appended,
                last_sync_failed_jobs=len(failed_job_errors),
                processing_job_counts=job_repo.count_by_status(),
                sync_job_counts=knowledge_repo.count_sync_jobs_by_status(target=self._target),
                daily_tokens_by_provider=ai_repo.get_daily_tokens_by_provider(),
                accounts=tuple(account_repo.list_collection_overviews()),
                last_daily_run_status=latest_run.status if latest_run else None,
                last_daily_run_at=latest_run.started_at if latest_run else None,
            )
