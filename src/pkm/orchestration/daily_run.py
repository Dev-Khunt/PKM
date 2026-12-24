"""End-to-end daily pipeline orchestrator and processing retry service."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from pkm.ai.factory import create_ai_service
from pkm.collectors.base import Collector
from pkm.collectors.chatgpt.collector import ChatGPTCollector
from pkm.collectors.service import CollectionRunSummary, CollectionService
from pkm.config.logging import mask_secrets
from pkm.config.settings import Settings
from pkm.database.repositories.operations import JobRepository, RunRepository
from pkm.domain.enums import CollectionStatus, JobStatus, Platform, RunStatus
from pkm.domain.exceptions import PKMError, SheetsSyncError
from pkm.integrations.google_sheets.sync_service import (
    GoogleSheetsSyncService,
    SheetsSyncSummary,
    create_google_sheets_client,
)
from pkm.normalization.redactor import SecretRedactor
from pkm.orchestration.checkpoints import OrchestrationCheckpoints
from pkm.orchestration.lock import DEFAULT_LOCK_PATH, ProcessLock
from pkm.processing.chunking import ChunkingConfig, ConversationChunker
from pkm.processing.eligibility import EligibilityConfig, EligibilityFilter
from pkm.processing.extraction import KnowledgeExtractor
from pkm.processing.pipeline import ProcessingPipeline, ProcessingRunSummary

logger = logging.getLogger(__name__)

CollectRunner = Callable[[bool], CollectionRunSummary]
ProcessRunner = Callable[[int], ProcessingRunSummary]
SyncRunner = Callable[[int, bool], SheetsSyncSummary]


@dataclass(frozen=True, slots=True)
class DailyRunReport:
    """Aggregate result of an end-to-end daily orchestration run."""

    run_id: str
    status: RunStatus
    collection: CollectionRunSummary | None = None
    processing: ProcessingRunSummary | None = None
    sheets_sync: SheetsSyncSummary | None = None
    requeued_deferred_count: int = 0
    collected_count: int = 0
    eligible_count: int = 0
    processed_count: int = 0
    failed_count: int = 0
    synced_count: int = 0
    summary_text: str = ""
    last_error: str | None = None

    @property
    def has_failures(self) -> bool:
        """Return True if the daily run did not finish with full SUCCEEDED status."""
        return self.status != RunStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class RetryProcessingReport:
    """Outcome of `pkm retry processing`."""

    requeued_count: int
    summary: ProcessingRunSummary


def build_processing_pipeline(
    *,
    session_factory: sessionmaker[Session],
    settings: Settings,
) -> tuple[ProcessingPipeline, Callable[[], None]]:
    """Construct a wired ProcessingPipeline and its cleanup callback."""
    ai_service = create_ai_service(settings, session_factory=session_factory)
    try:
        eligibility = EligibilityFilter(
            EligibilityConfig(
                min_total_chars=settings.eligibility_min_total_chars,
                min_assistant_chars=settings.eligibility_min_assistant_chars,
                exclusion_keywords=tuple(settings.eligibility_exclusion_keywords),
            )
        )
        redactor = SecretRedactor(extra_patterns=settings.redaction_extra_patterns)
        chunker = ConversationChunker(
            ChunkingConfig(max_chunk_tokens=settings.chunk_max_tokens)
        )
        extractor = KnowledgeExtractor(
            ai_service=ai_service,
            chunker=chunker,
            session_factory=session_factory,
        )
        pipeline = ProcessingPipeline(
            session_factory=session_factory,
            ai_service=ai_service,
            eligibility_filter=eligibility,
            redactor=redactor,
            extractor=extractor,
        )
    except Exception:
        ai_service.close()
        raise
    return pipeline, ai_service.close


def retry_processing_jobs(
    *,
    session_factory: sessionmaker[Session],
    pipeline: ProcessingPipeline,
    limit: int = 50,
    include_deferred: bool = False,
) -> RetryProcessingReport:
    """Re-queue failed (and optionally deferred) processing jobs and run them cleanly."""
    target_statuses = [JobStatus.FAILED]
    if include_deferred:
        target_statuses.append(JobStatus.DEFERRED)

    with session_factory() as session, session.begin():
        requeued_ids = JobRepository(session).requeue_by_statuses(
            target_statuses, limit=limit
        )

    if not requeued_ids:
        return RetryProcessingReport(requeued_count=0, summary=ProcessingRunSummary())

    summary = pipeline.process_pending_jobs(limit=len(requeued_ids), job_ids=requeued_ids)
    return RetryProcessingReport(requeued_count=len(requeued_ids), summary=summary)


class DailyRunOrchestrator:
    """Coordinate collect -> process -> sync stages under a single exclusive process lock."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        settings: Settings,
        lock_path: Path = DEFAULT_LOCK_PATH,
        collect_runner: CollectRunner | None = None,
        process_runner: ProcessRunner | None = None,
        sync_runner: SyncRunner | None = None,
        headless_override: bool | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._lock_path = lock_path
        self._collect_runner = collect_runner
        self._process_runner = process_runner
        self._sync_runner = sync_runner
        self._headless_override = headless_override
        self._checkpoints = OrchestrationCheckpoints(session_factory)

    def _default_collect(self, full_refresh: bool) -> CollectionRunSummary:
        effective_headless = (
            self._headless_override
            if self._headless_override is not None
            else self._settings.chatgpt_headless
        )
        collectors: dict[Platform, Collector] = {
            Platform.CHATGPT: ChatGPTCollector(
                base_url=self._settings.chatgpt_base_url,
                headless=effective_headless,
                timeout_ms=self._settings.browser_timeout_ms,
                diagnostics_dir=self._settings.diagnostics_dir,
                ignore_conversation_ids=self._settings.chatgpt_ignore_conversation_ids,
            )
        }
        service = CollectionService(
            session_factory=self._session_factory,
            collectors=collectors,
        )
        return service.collect_accounts(
            self._settings.get_account_configs(),
            top_n=self._settings.chatgpt_top_n_conversations,
            full_refresh=full_refresh,
        )

    def _default_process(self, limit: int) -> ProcessingRunSummary:
        pipeline, close_ai = build_processing_pipeline(
            session_factory=self._session_factory,
            settings=self._settings,
        )
        try:
            return pipeline.process_pending_jobs(limit=limit)
        finally:
            close_ai()

    def _default_sync(self, limit: int, retry_failed: bool) -> SheetsSyncSummary:
        with create_google_sheets_client(self._settings) as sheets_client:
            service = GoogleSheetsSyncService(
                session_factory=self._session_factory,
                client=sheets_client,
                timezone_name=self._settings.app_timezone,
            )
            return service.sync_pending_jobs(limit=limit, retry_failed=retry_failed)

    def run_daily(
        self,
        *,
        skip_collect: bool = False,
        skip_process: bool = False,
        skip_sync: bool = False,
        full_refresh: bool = False,
        process_limit: int = 100,
        sync_limit: int = 200,
        retry_deferred: bool = True,
    ) -> DailyRunReport:
        """Execute the full daily pipeline safely under an exclusive `flock` lock."""
        with ProcessLock(self._lock_path):
            run_id = self._start_run()
            collection: CollectionRunSummary | None = None
            processing: ProcessingRunSummary | None = None
            sheets_sync: SheetsSyncSummary | None = None
            requeued_deferred_count = 0
            stage_errors: list[str] = []

            try:
                # Stage 1: Collect recent conversations per account.
                if not skip_collect:
                    runner = self._collect_runner or self._default_collect
                    try:
                        collection = runner(full_refresh)
                    except Exception as exc:
                        err = mask_secrets(f"collect: {exc}")
                        logger.exception("Daily run collection stage failed")
                        stage_errors.append(err)

                # Stage 2: Re-queue prior budget-deferred jobs and process pending conversations.
                if not skip_process:
                    if retry_deferred:
                        with self._session_factory() as session, session.begin():
                            requeued_ids = JobRepository(session).requeue_by_statuses(
                                [JobStatus.DEFERRED], limit=process_limit
                            )
                            requeued_deferred_count = len(requeued_ids)
                    proc_runner = self._process_runner or self._default_process
                    try:
                        processing = proc_runner(process_limit)
                    except (PKMError, ValueError, Exception) as exc:
                        err = mask_secrets(f"process: {exc}")
                        logger.exception("Daily run processing stage failed")
                        stage_errors.append(err)

                # Stage 3: Sync pending + previously failed outbox jobs to Google Sheets.
                if not skip_sync:
                    if not self._settings.google_sheets_enabled:
                        sheets_sync = SheetsSyncSummary(enabled=False)
                    else:
                        sync_runner = self._sync_runner or self._default_sync
                        try:
                            sheets_sync = sync_runner(sync_limit, True)
                            self._checkpoints.save_sheets_sync(
                                status="failed" if sheets_sync.has_failures else "succeeded",
                                rows_updated=sheets_sync.rows_updated,
                                rows_appended=sheets_sync.rows_appended,
                                jobs_failed=sheets_sync.jobs_failed,
                            )
                        except (SheetsSyncError, Exception) as exc:
                            err = mask_secrets(f"sheets_sync: {exc}")
                            logger.error("Daily run Sheets sync stage failed: %s", err)
                            stage_errors.append(err)

                report = self._build_report(
                    run_id=run_id,
                    collection=collection,
                    processing=processing,
                    sheets_sync=sheets_sync,
                    requeued_deferred_count=requeued_deferred_count,
                    stage_errors=stage_errors,
                )
                self._finalize_run(report)
                return report
            except Exception as exc:
                err = mask_secrets(f"unexpected: {exc}")
                self._finalize_unexpected_failure(run_id, err)
                raise

    def _start_run(self) -> str:
        with self._session_factory() as session, session.begin():
            run = RunRepository(session).create_run()
            return run.id

    def _build_report(
        self,
        *,
        run_id: str,
        collection: CollectionRunSummary | None,
        processing: ProcessingRunSummary | None,
        sheets_sync: SheetsSyncSummary | None,
        requeued_deferred_count: int,
        stage_errors: list[str],
    ) -> DailyRunReport:
        collected_count = 0
        changed_count = 0
        coll_succeeded_accounts = 0
        coll_failed_accounts = 0
        detail_errors = list(stage_errors)

        if collection is not None:
            for acc in collection.accounts:
                collected_count += acc.fetched_count
                changed_count += acc.new_or_changed_count
                if acc.status == CollectionStatus.COLLECTED:
                    coll_succeeded_accounts += 1
                else:
                    coll_failed_accounts += 1
                    msg = acc.error_message or acc.status.value
                    detail_errors.append(mask_secrets(f"collect[{acc.account_key}]: {msg}"))

        eligible_count = 0
        processed_count = 0
        proc_failed = 0
        proc_deferred = 0
        proc_skipped = 0
        if processing is not None:
            processed_count = processing.processed_count
            proc_failed = processing.failed_count
            proc_deferred = processing.deferred_count
            proc_skipped = processing.skipped_count
            eligible_count = processed_count + proc_deferred + proc_failed
            for item in processing.results:
                if item.error_message:
                    detail_errors.append(
                        mask_secrets(f"process[{item.conversation_id}]: {item.error_message}")
                    )

        synced_count = 0
        sync_failed = 0
        sync_succeeded = False
        if sheets_sync is not None and sheets_sync.enabled:
            synced_count = sheets_sync.rows_updated + sheets_sync.rows_appended
            sync_failed = sheets_sync.jobs_failed
            if sheets_sync.error_message:
                detail_errors.append(mask_secrets(f"sheets_sync: {sheets_sync.error_message}"))
                if sync_failed == 0:
                    sync_failed = 1
            sync_succeeded = (not sheets_sync.has_failures) and (
                sheets_sync.jobs_succeeded > 0 or sheets_sync.status_tab_updated
            )

        total_failed = coll_failed_accounts + proc_failed + sync_failed + len(stage_errors)
        has_any_issue = bool(
            stage_errors
            or coll_failed_accounts > 0
            or proc_failed > 0
            or proc_deferred > 0
            or (sheets_sync is not None and sheets_sync.enabled and sheets_sync.has_failures)
        )
        has_any_success = bool(
            coll_succeeded_accounts > 0
            or processed_count > 0
            or proc_skipped > 0
            or sync_succeeded
        )

        if not has_any_issue:
            status = RunStatus.SUCCEEDED
        elif has_any_success:
            status = RunStatus.PARTIAL
        else:
            status = RunStatus.FAILED

        summary_parts = [
            f"collected={collected_count} (changed={changed_count})",
            f"processed={processed_count} (skipped={proc_skipped}, deferred={proc_deferred})",
            f"synced_rows={synced_count}",
            f"failed={total_failed}",
        ]
        if requeued_deferred_count > 0:
            summary_parts.append(f"resumed_deferred={requeued_deferred_count}")
        summary_text = " | ".join(summary_parts)
        last_error = "; ".join(detail_errors)[:2_000] if detail_errors else None

        return DailyRunReport(
            run_id=run_id,
            status=status,
            collection=collection,
            processing=processing,
            sheets_sync=sheets_sync,
            requeued_deferred_count=requeued_deferred_count,
            collected_count=collected_count,
            eligible_count=eligible_count,
            processed_count=processed_count,
            failed_count=total_failed,
            synced_count=synced_count,
            summary_text=summary_text,
            last_error=last_error,
        )

    def _finalize_run(self, report: DailyRunReport) -> None:
        with self._session_factory() as session, session.begin():
            repo = RunRepository(session)
            run = repo.get_by_id(report.run_id)
            if run is not None:
                repo.finalize_run(
                    run,
                    status=report.status,
                    collected_count=report.collected_count,
                    eligible_count=report.eligible_count,
                    processed_count=report.processed_count,
                    failed_count=report.failed_count,
                    synced_count=report.synced_count,
                    summary=report.summary_text,
                    last_error=report.last_error,
                )
        self._checkpoints.save_daily_run(
            run_id=report.run_id,
            status=report.status.value,
            collected_count=report.collected_count,
            processed_count=report.processed_count,
            failed_count=report.failed_count,
            synced_count=report.synced_count,
        )

    def _finalize_unexpected_failure(self, run_id: str, error_message: str) -> None:
        with self._session_factory() as session, session.begin():
            repo = RunRepository(session)
            run = repo.get_by_id(run_id)
            if run is not None:
                repo.finalize_run(
                    run,
                    status=RunStatus.FAILED,
                    failed_count=1,
                    summary="Daily run aborted due to unexpected error.",
                    last_error=error_message,
                )
