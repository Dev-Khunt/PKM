"""Repositories for processing jobs, checkpoints, AI usage, and daily runs."""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pkm.config.logging import mask_secrets
from pkm.database.models.operations import AIUsage, Checkpoint, DailyRun, ProcessingJob
from pkm.database.models.sources import Conversation
from pkm.domain.enums import JobStatus, JobType, ProcessingStatus, RunStatus
from pkm.utils.dates import utc_now


class JobRepository:
    """Data access helpers for `processing_jobs`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create(
        self,
        *,
        job_type: JobType,
        account_id: str | None = None,
        conversation_id: str | None = None,
    ) -> ProcessingJob:
        """Idempotently enqueue a pending processing job (deduplicating per conversation)."""
        if conversation_id is not None and job_type == JobType.EXTRACT_KNOWLEDGE:
            existing_stmt = (
                select(ProcessingJob)
                .where(
                    ProcessingJob.conversation_id == conversation_id,
                    ProcessingJob.job_type == job_type.value,
                    ProcessingJob.status == JobStatus.PENDING.value,
                )
                .order_by(ProcessingJob.scheduled_at.asc(), ProcessingJob.id.asc())
                .limit(1)
            )
            existing = self._session.scalar(existing_stmt)
            if existing is not None:
                return existing

        job = ProcessingJob(
            job_type=job_type.value,
            account_id=account_id,
            conversation_id=conversation_id,
            status=JobStatus.PENDING.value,
        )
        self._session.add(job)
        self._session.flush()
        return job

    def get_by_id(self, job_id: str) -> ProcessingJob | None:
        """Fetch a processing job by primary key."""
        return self._session.get(ProcessingJob, job_id)

    def list_by_status(self, status: JobStatus, *, limit: int = 100) -> list[ProcessingJob]:
        """List processing jobs matching a given status."""
        stmt = (
            select(ProcessingJob)
            .where(ProcessingJob.status == status.value)
            .order_by(ProcessingJob.scheduled_at.asc())
            .limit(limit)
        )
        return list(self._session.scalars(stmt))

    def list_pending_for_conversation(self, conversation_id: str) -> list[ProcessingJob]:
        """List pending or deferred processing jobs for a specific conversation."""
        stmt = (
            select(ProcessingJob)
            .where(
                ProcessingJob.conversation_id == conversation_id,
                ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.DEFERRED.value]),
            )
            .order_by(ProcessingJob.scheduled_at.asc())
        )
        return list(self._session.scalars(stmt))

    def mark_running(self, job: ProcessingJob) -> ProcessingJob:
        """Mark a job as running and increment its attempt counter."""
        now = utc_now()
        job.status = JobStatus.RUNNING.value
        job.attempt_count += 1
        job.started_at = now
        job.last_error = None
        job.updated_at = now
        self._session.flush()
        return job

    def mark_succeeded(self, job: ProcessingJob) -> ProcessingJob:
        """Mark a job as completed successfully."""
        now = utc_now()
        job.status = JobStatus.SUCCEEDED.value
        job.completed_at = now
        job.last_error = None
        job.updated_at = now
        self._session.flush()
        return job

    def mark_failed(self, job: ProcessingJob, *, error: str) -> ProcessingJob:
        """Mark a job as failed with a bounded diagnostic error message."""
        now = utc_now()
        job.status = JobStatus.FAILED.value
        job.completed_at = now
        job.last_error = error[:2_000]
        job.updated_at = now
        self._session.flush()
        return job

    def mark_deferred(self, job: ProcessingJob, *, reason: str) -> ProcessingJob:
        """Defer a job cleanly (e.g., on budget exhaustion) for later resumption."""
        now = utc_now()
        job.status = JobStatus.DEFERRED.value
        job.last_error = reason[:2_000]
        job.updated_at = now
        self._session.flush()
        return job

    def count_by_status(self) -> dict[str, int]:
        """Return processing job counts grouped by status."""
        stmt = select(ProcessingJob.status, func.count()).group_by(ProcessingJob.status)
        return {str(status): int(count) for status, count in self._session.execute(stmt)}

    def requeue_by_statuses(
        self, statuses: list[JobStatus], *, limit: int = 50
    ) -> list[str]:
        """Reset matching failed/deferred jobs back to PENDING and return their IDs."""
        if not statuses or limit <= 0:
            return []
        status_values = [status.value for status in statuses]
        stmt = (
            select(ProcessingJob)
            .where(ProcessingJob.status.in_(status_values))
            .order_by(ProcessingJob.scheduled_at.asc(), ProcessingJob.id.asc())
            .limit(limit)
        )
        jobs = list(self._session.scalars(stmt))
        if not jobs:
            return []

        now = utc_now()
        requeued_ids: list[str] = []
        conv_ids: set[str] = set()
        for job in jobs:
            job.status = JobStatus.PENDING.value
            job.completed_at = None
            job.updated_at = now
            requeued_ids.append(job.id)
            if job.conversation_id is not None:
                conv_ids.add(job.conversation_id)

        if conv_ids:
            resettable_conv_statuses = {
                ProcessingStatus.FAILED.value,
                ProcessingStatus.DEFERRED_BUDGET.value,
            }
            conv_stmt = select(Conversation).where(Conversation.id.in_(conv_ids))
            for conv in self._session.scalars(conv_stmt):
                if conv.processing_status in resettable_conv_statuses:
                    conv.processing_status = ProcessingStatus.PENDING.value

        self._session.flush()
        return requeued_ids


class CheckpointRepository:
    """Data access helpers for `checkpoints`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, *, scope: str, scope_key: str) -> Checkpoint | None:
        """Fetch a checkpoint by scope and key."""
        stmt = select(Checkpoint).where(
            Checkpoint.scope == scope, Checkpoint.scope_key == scope_key
        )
        return self._session.scalar(stmt)

    def upsert(self, *, scope: str, scope_key: str, checkpoint_value: str) -> Checkpoint:
        """Create or update a checkpoint value."""
        existing = self.get(scope=scope, scope_key=scope_key)
        if existing is not None:
            existing.checkpoint_value = checkpoint_value
            existing.updated_at = utc_now()
            self._session.flush()
            return existing

        checkpoint = Checkpoint(
            scope=scope, scope_key=scope_key, checkpoint_value=checkpoint_value
        )
        self._session.add(checkpoint)
        self._session.flush()
        return checkpoint

    def delete(self, *, scope: str, scope_key: str) -> bool:
        """Delete a checkpoint by scope and key. Returns True if a row was deleted."""
        existing = self.get(scope=scope, scope_key=scope_key)
        if existing is None:
            return False
        self._session.delete(existing)
        self._session.flush()
        return True

    def list_by_scope(self, scope: str) -> list[Checkpoint]:
        """List all checkpoints for a given scope ordered by key."""
        stmt = (
            select(Checkpoint)
            .where(Checkpoint.scope == scope)
            .order_by(Checkpoint.scope_key.asc())
        )
        return list(self._session.scalars(stmt))


class RunRepository:
    """Data access helpers for `daily_runs`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create_run(self) -> DailyRun:
        """Start and flush a new daily run record."""
        run = DailyRun(status=RunStatus.RUNNING.value)
        self._session.add(run)
        self._session.flush()
        return run

    def get_by_id(self, run_id: str) -> DailyRun | None:
        """Fetch a daily run record by primary key."""
        return self._session.get(DailyRun, run_id)

    def get_latest(self) -> DailyRun | None:
        """Return the most recently started daily run."""
        stmt = select(DailyRun).order_by(DailyRun.started_at.desc(), DailyRun.id.desc()).limit(1)
        return self._session.scalar(stmt)

    def finalize_run(
        self,
        run: DailyRun,
        *,
        status: RunStatus,
        collected_count: int = 0,
        eligible_count: int = 0,
        processed_count: int = 0,
        failed_count: int = 0,
        synced_count: int = 0,
        summary: str | None = None,
        last_error: str | None = None,
    ) -> DailyRun:
        """Finalize a daily run record with outcome counts and secret-scrubbed error text."""
        run.finished_at = utc_now()
        run.status = status.value
        run.collected_count = max(collected_count, 0)
        run.eligible_count = max(eligible_count, 0)
        run.processed_count = max(processed_count, 0)
        run.failed_count = max(failed_count, 0)
        run.synced_count = max(synced_count, 0)
        run.summary = mask_secrets(summary)[:2_000] if summary else None
        run.last_error = mask_secrets(last_error)[:2_000] if last_error else None
        self._session.flush()
        return run


class AIUsageRepository:
    """Data access helpers for `ai_usage` audit records and daily token budgets."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(
        self,
        *,
        provider: str,
        model: str,
        operation: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        request_status: str = "succeeded",
        estimated_cost: float = 0.0,
        error_code: str | None = None,
        job_id: str | None = None,
    ) -> AIUsage:
        """Persist a single AI request usage/outcome row."""
        row = AIUsage(
            provider=provider,
            model=model,
            operation=operation,
            input_tokens=max(input_tokens, 0),
            output_tokens=max(output_tokens, 0),
            estimated_cost=max(estimated_cost, 0.0),
            request_status=request_status,
            error_code=error_code,
            job_id=job_id,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def get_daily_tokens(
        self, *, provider: str | None = None, since: datetime | None = None
    ) -> int:
        """Sum total input+output tokens recorded since UTC midnight (or `since`)."""
        cutoff = since or utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
        stmt = select(
            func.coalesce(func.sum(AIUsage.input_tokens + AIUsage.output_tokens), 0)
        ).where(AIUsage.created_at >= cutoff)
        if provider is not None:
            stmt = stmt.where(AIUsage.provider == provider)
        total = self._session.scalar(stmt)
        return int(total or 0)

    def get_daily_tokens_by_provider(
        self, *, since: datetime | None = None
    ) -> dict[str, int]:
        """Return total input+output tokens recorded since UTC midnight grouped by provider."""
        cutoff = since or utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
        stmt = (
            select(
                AIUsage.provider,
                func.coalesce(func.sum(AIUsage.input_tokens + AIUsage.output_tokens), 0),
            )
            .where(AIUsage.created_at >= cutoff)
            .group_by(AIUsage.provider)
        )
        return {str(provider): int(total or 0) for provider, total in self._session.execute(stmt)}

    def list_recent(self, *, limit: int = 50) -> list[AIUsage]:
        """Return the most recent AI usage audit rows."""
        stmt = select(AIUsage).order_by(AIUsage.created_at.desc()).limit(limit)
        return list(self._session.scalars(stmt))

