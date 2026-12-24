"""Local-only operational status report for `pkm status`."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from pkm.config.logging import mask_secrets
from pkm.config.settings import Settings
from pkm.database.repositories.accounts import AccountCollectionOverview, AccountRepository
from pkm.database.repositories.knowledge import KnowledgeRepository
from pkm.database.repositories.operations import AIUsageRepository, JobRepository, RunRepository
from pkm.integrations.google_sheets.mapper import format_timestamp_for_sheet
from pkm.utils.dates import utc_now


@dataclass(frozen=True, slots=True)
class SystemStatusReport:
    """Snapshot of PKM operational health loaded purely from local SQLite."""

    generated_at: datetime
    timezone_name: str
    last_run_id: str | None
    last_run_status: str | None
    last_run_started_at: datetime | None
    last_run_finished_at: datetime | None
    last_run_collected: int
    last_run_processed: int
    last_run_failed: int
    last_run_synced: int
    last_run_summary: str | None
    last_run_error: str | None
    accounts: tuple[AccountCollectionOverview, ...]
    active_knowledge_items: int
    processing_job_counts: dict[str, int]
    sync_job_counts: dict[str, int]
    daily_tokens_by_provider: dict[str, int]
    primary_provider: str
    primary_daily_budget: int
    fallback_provider: str | None
    fallback_daily_budget: int
    google_sheets_enabled: bool


def load_system_status(
    session_factory: sessionmaker[Session], settings: Settings
) -> SystemStatusReport:
    """Query local SQLite for operational health with zero external network calls."""
    with session_factory() as session:
        run_repo = RunRepository(session)
        acc_repo = AccountRepository(session)
        know_repo = KnowledgeRepository(session)
        job_repo = JobRepository(session)
        ai_repo = AIUsageRepository(session)

        latest_run = run_repo.get_latest()
        return SystemStatusReport(
            generated_at=utc_now(),
            timezone_name=settings.app_timezone,
            last_run_id=latest_run.id if latest_run else None,
            last_run_status=latest_run.status if latest_run else None,
            last_run_started_at=latest_run.started_at if latest_run else None,
            last_run_finished_at=latest_run.finished_at if latest_run else None,
            last_run_collected=latest_run.collected_count if latest_run else 0,
            last_run_processed=latest_run.processed_count if latest_run else 0,
            last_run_failed=latest_run.failed_count if latest_run else 0,
            last_run_synced=latest_run.synced_count if latest_run else 0,
            last_run_summary=latest_run.summary if latest_run else None,
            last_run_error=latest_run.last_error if latest_run else None,
            accounts=tuple(acc_repo.list_collection_overviews()),
            active_knowledge_items=know_repo.count_active_items(),
            processing_job_counts=job_repo.count_by_status(),
            sync_job_counts=know_repo.count_sync_jobs_by_status(target="google_sheets"),
            daily_tokens_by_provider=ai_repo.get_daily_tokens_by_provider(),
            primary_provider=settings.ai_provider,
            primary_daily_budget=settings.ai_daily_token_budget,
            fallback_provider=(
                settings.ai_fallback_provider if settings.ai_fallback_enabled else None
            ),
            fallback_daily_budget=settings.ai_fallback_daily_token_budget,
            google_sheets_enabled=settings.google_sheets_enabled,
        )


def format_system_status_report(report: SystemStatusReport) -> str:
    """Format SystemStatusReport into a clean, readable terminal dashboard."""
    tz = report.timezone_name
    lines: list[str] = [
        f"PKM System Status ({format_timestamp_for_sheet(report.generated_at, tz)} {tz})",
        "=" * 60,
    ]

    if report.last_run_id is None:
        lines.append("Last Daily Run : none")
    else:
        started = format_timestamp_for_sheet(report.last_run_started_at, tz)
        finished = (
            format_timestamp_for_sheet(report.last_run_finished_at, tz)
            if report.last_run_finished_at
            else "in_progress"
        )
        lines.append(
            f"Last Daily Run : {report.last_run_status} "
            f"(started={started}, finished={finished})"
        )
        lines.append(
            f"  Counts       : collected={report.last_run_collected} "
            f"processed={report.last_run_processed} "
            f"failed={report.last_run_failed} synced={report.last_run_synced}"
        )
        if report.last_run_summary:
            lines.append(f"  Summary      : {mask_secrets(report.last_run_summary)}")
        if report.last_run_error:
            lines.append(f"  Last Error   : {mask_secrets(report.last_run_error)}")

    lines.append(f"Knowledge Base : {report.active_knowledge_items} active items")

    proc_pending = report.processing_job_counts.get("pending", 0)
    proc_deferred = report.processing_job_counts.get("deferred", 0)
    proc_failed = report.processing_job_counts.get("failed", 0)
    proc_succeeded = report.processing_job_counts.get("succeeded", 0)
    lines.append(
        f"Processing Jobs: pending={proc_pending} deferred={proc_deferred} "
        f"failed={proc_failed} succeeded={proc_succeeded}"
    )

    sync_pending = report.sync_job_counts.get("pending", 0)
    sync_failed = report.sync_job_counts.get("failed", 0)
    sync_succeeded = report.sync_job_counts.get("succeeded", 0)
    sheets_mode = "enabled" if report.google_sheets_enabled else "disabled"
    lines.append(
        f"Sheets Outbox  : ({sheets_mode}) pending={sync_pending} "
        f"failed={sync_failed} succeeded={sync_succeeded}"
    )

    primary_used = report.daily_tokens_by_provider.get(report.primary_provider, 0)
    lines.append(
        f"AI Usage Today : {report.primary_provider}={primary_used:,}"
        f"/{report.primary_daily_budget:,} tokens"
    )
    if report.fallback_provider:
        fb_used = report.daily_tokens_by_provider.get(report.fallback_provider, 0)
        lines.append(
            f"  Fallback     : {report.fallback_provider}={fb_used:,}"
            f"/{report.fallback_daily_budget:,} tokens"
        )
    for provider, tokens in sorted(report.daily_tokens_by_provider.items()):
        if provider not in {report.primary_provider, report.fallback_provider}:
            lines.append(f"  Other ({provider}): {tokens:,} tokens")

    lines.append("Accounts:")
    if not report.accounts:
        lines.append("  (none collected yet)")
    else:
        for acc in report.accounts:
            last_time = (
                format_timestamp_for_sheet(acc.last_collected_at, tz)
                if acc.last_collected_at
                else "never"
            )
            state = acc.last_collection_status or "never_collected"
            enabled_tag = "enabled" if acc.enabled else "disabled"
            lines.append(
                f"  - {acc.account_key} ({acc.platform}, {enabled_tag}): "
                f"status={state}, chats={acc.conversation_count}, last={last_time}"
            )

    return "\n".join(lines)
