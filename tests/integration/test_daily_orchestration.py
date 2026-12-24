"""Offline integration tests for daily orchestration, status reporting, and job retries."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from pkm.ai.interfaces import AIProvider, AITokenUsage
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.cli.commands import app
from pkm.collectors.service import AccountPersistStats, CollectionRunSummary
from pkm.config.settings import Settings
from pkm.database.base import Base
from pkm.database.models.operations import DailyRun, ProcessingJob
from pkm.database.repositories.accounts import AccountRepository
from pkm.database.repositories.conversations import ConversationRepository, MessageInput
from pkm.database.repositories.knowledge import KnowledgeRepository
from pkm.database.repositories.operations import AIUsageRepository, JobRepository
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import (
    CollectionStatus,
    JobStatus,
    JobType,
    MessageRole,
    Platform,
    ProcessingStatus,
    RunStatus,
)
from pkm.domain.exceptions import RunLockError
from pkm.integrations.google_sheets.sync_service import SheetsSyncSummary
from pkm.normalization.hashing import compute_message_hash
from pkm.orchestration.checkpoints import (
    DAILY_RUN_CHECKPOINT_SCOPE,
    SHEETS_SYNC_CHECKPOINT_SCOPE,
    OrchestrationCheckpoints,
)
from pkm.orchestration.daily_run import DailyRunOrchestrator, retry_processing_jobs
from pkm.orchestration.lock import ProcessLock
from pkm.orchestration.status import format_system_status_report, load_system_status
from pkm.processing.pipeline import (
    ConversationProcessResult,
    ProcessingPipeline,
    ProcessingRunSummary,
)


def _make_db(tmp_path: Path, name: str = "orch.db") -> tuple[sessionmaker[Session], Any, Path]:
    db_path = tmp_path / name
    engine = create_db_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    return create_session_factory(engine), engine, db_path


class _StaticExtractionProvider(AIProvider):
    """Offline mock AI provider returning valid ExtractionResponse payload."""

    def __init__(self) -> None:
        self.calls = 0

    @property
    def provider_name(self) -> str:
        return "groq"

    @property
    def last_usage(self) -> AITokenUsage | None:
        return AITokenUsage(input_tokens=150, output_tokens=120)

    def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        self.calls += 1
        return {
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Technical explanation of POSIX flock.",
            },
            "knowledge_items": [
                {
                    "title": "POSIX flock Non-Blocking Locks",
                    "category": "Programming & Software Engineering",
                    "subcategory": "Linux Systems",
                    "knowledge_type": "concept",
                    "summary": "Use LOCK_EX | LOCK_NB with flock to stop overlapping runs.",
                    "detailed_explanation": (
                        "fcntl.flock acquires an advisory lock on an open file descriptor. "
                        "Combining LOCK_EX with LOCK_NB fails fast with BlockingIOError."
                    ),
                    "key_takeaways": [
                        "Do not unlink an active flock file while releasing it",
                        "Use 0600 permissions for private lock files",
                    ],
                    "practical_applications": ["Guard scheduled CLI pipelines"],
                    "learning_status": "practiced",
                    "confidence": 0.92,
                    "source_message_ids": ["m0", "m1"],
                }
            ],
        }

    def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> str:
        return "ok"


def test_daily_orchestrator_happy_path_persists_run_checkpoints_and_status(
    tmp_path: Path,
) -> None:
    session_factory, engine, _ = _make_db(tmp_path)
    try:
        settings = Settings(
            google_sheets_enabled=True,
            app_timezone="Asia/Kolkata",
        )
        lock_path = tmp_path / "pkm-daily.lock"

        def fake_collect(full_refresh: bool) -> CollectionRunSummary:
            assert full_refresh is False
            return CollectionRunSummary(
                accounts=[
                    AccountPersistStats(
                        account_key="account_a",
                        status=CollectionStatus.COLLECTED,
                        fetched_count=4,
                        new_or_changed_count=2,
                        unchanged_count=2,
                    )
                ]
            )

        def fake_process(limit: int) -> ProcessingRunSummary:
            assert limit == 100
            return ProcessingRunSummary(
                results=[
                    ConversationProcessResult(
                        conversation_id="conv_1",
                        status=ProcessingStatus.PROCESSED,
                        items_created=2,
                    ),
                    ConversationProcessResult(
                        conversation_id="conv_2",
                        status=ProcessingStatus.SKIPPED_LOW_VALUE,
                    ),
                ]
            )

        def fake_sync(limit: int, retry_failed: bool) -> SheetsSyncSummary:
            assert limit == 200
            assert retry_failed is True
            return SheetsSyncSummary(
                enabled=True,
                jobs_claimed=2,
                jobs_succeeded=2,
                jobs_failed=0,
                rows_updated=1,
                rows_appended=1,
                status_tab_updated=True,
            )

        orchestrator = DailyRunOrchestrator(
            session_factory=session_factory,
            settings=settings,
            lock_path=lock_path,
            collect_runner=fake_collect,
            process_runner=fake_process,
            sync_runner=fake_sync,
        )
        report = orchestrator.run_daily()

        assert report.status == RunStatus.SUCCEEDED
        assert not report.has_failures
        assert report.collected_count == 4
        assert report.eligible_count == 1
        assert report.processed_count == 1
        assert report.failed_count == 0
        assert report.synced_count == 2

        with session_factory() as session:
            runs = list(session.scalars(select(DailyRun)))
            assert len(runs) == 1
            assert runs[0].status == RunStatus.SUCCEEDED.value
            assert runs[0].finished_at is not None
            assert runs[0].synced_count == 2

        checkpoints = OrchestrationCheckpoints(session_factory)
        daily_ckpt = checkpoints.get_latest(scope=DAILY_RUN_CHECKPOINT_SCOPE, scope_key="latest")
        sheets_ckpt = checkpoints.get_latest(
            scope=SHEETS_SYNC_CHECKPOINT_SCOPE, scope_key="google_sheets"
        )
        assert daily_ckpt is not None and daily_ckpt["status"] == "succeeded"
        assert sheets_ckpt is not None and sheets_ckpt["rows_appended"] == 1

        status_report = load_system_status(session_factory, settings)
        rendered = format_system_status_report(status_report)
        assert "Last Daily Run : succeeded" in rendered
        assert "collected=4 processed=1 failed=0 synced=2" in rendered
    finally:
        engine.dispose()


def test_daily_orchestrator_handles_partial_failures_and_scrubs_secrets(tmp_path: Path) -> None:
    session_factory, engine, _ = _make_db(tmp_path)
    try:
        settings = Settings(google_sheets_enabled=True)
        lock_path = tmp_path / "pkm-partial.lock"

        def fake_collect(_full_refresh: bool) -> CollectionRunSummary:
            return CollectionRunSummary(
                accounts=[
                    AccountPersistStats(
                        account_key="account_a",
                        status=CollectionStatus.AUTH_REQUIRED,
                        error_message="Login required for account_a",
                    ),
                    AccountPersistStats(
                        account_key="account_b",
                        status=CollectionStatus.COLLECTED,
                        fetched_count=3,
                        new_or_changed_count=1,
                    ),
                ]
            )

        def fake_process(_limit: int) -> ProcessingRunSummary:
            return ProcessingRunSummary(
                results=[
                    ConversationProcessResult(
                        conversation_id="conv_ok",
                        status=ProcessingStatus.PROCESSED,
                        items_created=1,
                    )
                ]
            )

        def failing_sync(_limit: int, _retry_failed: bool) -> SheetsSyncSummary:
            return SheetsSyncSummary(
                enabled=True,
                jobs_claimed=1,
                jobs_succeeded=0,
                jobs_failed=1,
                status_tab_updated=False,
                error_message="503 outage using ya29.a0AfH6SMLeakedBearerSecretToken99999",
            )

        orchestrator = DailyRunOrchestrator(
            session_factory=session_factory,
            settings=settings,
            lock_path=lock_path,
            collect_runner=fake_collect,
            process_runner=fake_process,
            sync_runner=failing_sync,
        )
        report = orchestrator.run_daily()

        assert report.status == RunStatus.PARTIAL
        assert report.has_failures
        assert report.last_error is not None
        assert "ya29." not in report.last_error
        assert "[REDACTED]" in report.last_error
        assert "auth_required" in report.last_error.lower() or "Login required" in report.last_error

        status_text = format_system_status_report(load_system_status(session_factory, settings))
        assert "Last Daily Run : partial" in status_text
        assert "ya29." not in status_text
    finally:
        engine.dispose()


def test_daily_orchestrator_blocks_overlapping_run_via_flock(tmp_path: Path) -> None:
    session_factory, engine, _ = _make_db(tmp_path)
    try:
        settings = Settings(google_sheets_enabled=False)
        lock_path = tmp_path / "pkm-overlap.lock"
        orchestrator = DailyRunOrchestrator(
            session_factory=session_factory,
            settings=settings,
            lock_path=lock_path,
        )

        with ProcessLock(lock_path), pytest.raises(RunLockError):
            orchestrator.run_daily(skip_collect=True, skip_process=True, skip_sync=True)

        # Confirm blocked run never created a bogus daily_runs entry.
        with session_factory() as session:
            assert list(session.scalars(select(DailyRun))) == []
    finally:
        engine.dispose()


def test_retry_processing_and_daily_deferred_resumption(tmp_path: Path) -> None:
    session_factory, engine, _ = _make_db(tmp_path)
    try:
        with session_factory() as session:
            acc = AccountRepository(session).upsert(
                account_key="account_a",
                platform=Platform.CHATGPT,
                display_name="ChatGPT Account A",
            )
            conv_repo = ConversationRepository(session)
            job_repo = JobRepository(session)

            # Seed 2 conversations: one FAILED job, one DEFERRED job, plus an unrelated PENDING job.
            conv_failed, _ = conv_repo.upsert_conversation(
                account_id=acc.id,
                source_conversation_id="src-failed",
                title="POSIX flock Guide",
                content_hash="hash_failed",
                collection_status=CollectionStatus.COLLECTED,
            )
            conv_repo.replace_messages(
                conversation_id=conv_failed.id,
                messages=[
                    MessageInput(
                        role=MessageRole.USER,
                        content="How do I prevent overlapping Linux scheduled jobs with flock?",
                        sequence_number=0,
                        content_hash=compute_message_hash("user", "q1"),
                    ),
                    MessageInput(
                        role=MessageRole.ASSISTANT,
                        content=(
                            "Use fcntl.flock with LOCK_EX | LOCK_NB on a dedicated lock file. "
                            "Do not unlink the lock file on release because another process "
                            "could create a new inode and acquire a second lock concurrently."
                        ),
                        sequence_number=1,
                        content_hash=compute_message_hash("assistant", "a1"),
                    ),
                ],
            )
            conv_repo.update_processing_status(conv_failed.id, ProcessingStatus.FAILED)
            failed_job = job_repo.create(
                job_type=JobType.EXTRACT_KNOWLEDGE,
                account_id=acc.id,
                conversation_id=conv_failed.id,
            )
            job_repo.mark_failed(failed_job, error="Temporary upstream timeout")

            conv_deferred, _ = conv_repo.upsert_conversation(
                account_id=acc.id,
                source_conversation_id="src-deferred",
                title="Deferred Topic",
                content_hash="hash_deferred",
                collection_status=CollectionStatus.COLLECTED,
            )
            conv_repo.update_processing_status(conv_deferred.id, ProcessingStatus.DEFERRED_BUDGET)
            deferred_job = job_repo.create(
                job_type=JobType.EXTRACT_KNOWLEDGE,
                account_id=acc.id,
                conversation_id=conv_deferred.id,
            )
            job_repo.mark_deferred(deferred_job, reason="Daily budget reached")

            failed_job_id = failed_job.id
            deferred_job_id = deferred_job.id
            session.commit()

        provider = _StaticExtractionProvider()
        ai_service = AIService(
            primary=AIProviderEndpoint(
                provider=provider,
                model="mock-model",
                limiter=TokenBudgetLimiter(
                    provider_name="groq",
                    tokens_per_minute=100_000,
                    daily_token_budget=100_000,
                ),
                retry_policy=RetryPolicy(max_retries=0),
            ),
            session_factory=session_factory,
        )
        pipeline = ProcessingPipeline(session_factory=session_factory, ai_service=ai_service)

        # Retry FAILED jobs only -> deferred job must remain deferred!
        retry_report = retry_processing_jobs(
            session_factory=session_factory,
            pipeline=pipeline,
            limit=10,
            include_deferred=False,
        )
        assert retry_report.requeued_count == 1
        assert retry_report.summary.processed_count == 1
        assert retry_report.summary.items_created == 1

        with session_factory() as session:
            refreshed_failed = session.get(ProcessingJob, failed_job_id)
            refreshed_deferred = session.get(ProcessingJob, deferred_job_id)
            assert refreshed_failed is not None
            assert refreshed_failed.status == JobStatus.SUCCEEDED.value
            assert refreshed_deferred is not None
            assert refreshed_deferred.status == JobStatus.DEFERRED.value
            assert KnowledgeRepository(session).count_active_items() == 1

        # Now verify DailyRunOrchestrator automatically re-queues DEFERRED jobs on next daily run.
        seen_deferred_pending = {"count": 0}

        def inspect_process(_limit: int) -> ProcessingRunSummary:
            with session_factory() as session:
                pending = JobRepository(session).list_by_status(JobStatus.PENDING)
                seen_deferred_pending["count"] = len(pending)
            return ProcessingRunSummary()

        orchestrator = DailyRunOrchestrator(
            session_factory=session_factory,
            settings=Settings(google_sheets_enabled=False),
            lock_path=tmp_path / "pkm-deferred.lock",
            process_runner=inspect_process,
        )
        daily_report = orchestrator.run_daily(skip_collect=True, skip_sync=True)
        assert daily_report.requeued_deferred_count == 1
        assert seen_deferred_pending["count"] == 1
    finally:
        engine.dispose()


def test_cli_orchestration_commands_help_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_factory, engine, db_path = _make_db(tmp_path, name="cli_status.db")
    try:
        with session_factory() as session:
            AIUsageRepository(session).record(
                provider="groq",
                model="openai/gpt-oss-120b",
                operation="extract_knowledge",
                input_tokens=500,
                output_tokens=200,
            )
            session.commit()
    finally:
        engine.dispose()

    runner = CliRunner()
    for args in (
        ["run", "daily", "--help"],
        ["retry", "processing", "--help"],
        ["status", "--help"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 0

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    status_res = runner.invoke(app, ["status"])
    assert status_res.exit_code == 0
    assert "PKM System Status" in status_res.output
    assert "groq=700/" in status_res.output
