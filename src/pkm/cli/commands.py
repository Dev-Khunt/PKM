"""CLI commands for PKM administration and operations."""

import logging
from pathlib import Path
from typing import Annotated

import typer
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from pkm import __version__
from pkm.ai.factory import create_ai_service
from pkm.collectors.base import Collector
from pkm.collectors.chatgpt.collector import ChatGPTCollector
from pkm.collectors.service import CollectionService
from pkm.config.logging import configure_logging, mask_secrets
from pkm.config.settings import AccountConfig, get_settings
from pkm.database.backup import backup_sqlite_db
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import Platform
from pkm.domain.exceptions import RunLockError, SheetsSyncError
from pkm.integrations.google_sheets.sync_service import (
    GoogleSheetsSyncService,
    create_google_sheets_client,
)
from pkm.normalization.redactor import SecretRedactor
from pkm.orchestration.daily_run import (
    DailyRunOrchestrator,
    build_processing_pipeline,
    retry_processing_jobs,
)
from pkm.orchestration.status import format_system_status_report, load_system_status
from pkm.processing.chunking import ChunkingConfig, ConversationChunker
from pkm.processing.eligibility import EligibilityConfig, EligibilityFilter
from pkm.processing.extraction import KnowledgeExtractor
from pkm.processing.pipeline import ProcessingPipeline

logger = logging.getLogger(__name__)

app = typer.Typer(
    name="pkm",
    help="Local-first Personal Knowledge Management CLI.",
    no_args_is_help=True,
)
db_app = typer.Typer(name="db", help="Database management commands.", no_args_is_help=True)
app.add_typer(db_app, name="db")
sync_app = typer.Typer(name="sync", help="External synchronization commands.", no_args_is_help=True)
app.add_typer(sync_app, name="sync")
run_app = typer.Typer(name="run", help="Automated pipeline run commands.", no_args_is_help=True)
app.add_typer(run_app, name="run")
retry_app = typer.Typer(name="retry", help="Retry failed pipeline jobs.", no_args_is_help=True)
app.add_typer(retry_app, name="retry")


@app.command()
def version() -> None:
    """Print the installed PKM version."""
    typer.echo(f"pkm {__version__}")


@app.command("check-config")
def check_config() -> None:
    """Validate application settings and initialize logging."""
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info(
        "Configuration loaded (env=%s, provider=%s, model=%s, top_n=%d)",
        settings.app_env,
        settings.ai_provider,
        settings.ai_model,
        settings.chatgpt_top_n_conversations,
    )
    fallback_desc = (
        f"{settings.ai_fallback_provider}/{settings.ai_fallback_model}"
        if settings.ai_fallback_enabled and settings.ai_fallback_provider
        else "disabled"
    )
    typer.echo(
        f"Config OK | env={settings.app_env} | tz={settings.app_timezone} "
        f"| provider={settings.ai_provider} | model={settings.ai_model} "
        f"| fallback={fallback_desc}"
    )


@db_app.command("upgrade")
def db_upgrade(
    revision: Annotated[str, typer.Option(help="Target Alembic revision.")] = "head",
) -> None:
    """Apply Alembic database migrations."""
    settings = get_settings()
    configure_logging(settings.log_level)
    ini_path = Path("alembic.ini")
    if not ini_path.exists():
        raise typer.BadParameter("alembic.ini not found in current working directory.")

    cfg = AlembicConfig(str(ini_path))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    alembic_command.upgrade(cfg, revision)
    typer.echo(f"Database migrated to {revision}.")


@app.command()
def backup(
    backup_dir: Annotated[
        Path, typer.Option(help="Directory where SQLite backups are written.")
    ] = Path("./data/backups"),
    keep: Annotated[
        int,
        typer.Option(
            min=0,
            max=365,
            help="Number of most recent backups to retain (0 keeps all).",
        ),
    ] = 14,
) -> None:
    """Create and verify a safe online SQLite backup using sqlite3.Connection.backup()."""
    settings = get_settings()
    configure_logging(settings.log_level)
    keep_latest = keep if keep > 0 else None
    dest_path = backup_sqlite_db(settings.database_url, backup_dir, keep_latest=keep_latest)
    typer.echo(f"Backup created: {dest_path} (integrity_check=ok)")


def _resolve_account(account_key: str, accounts: list[AccountConfig]) -> AccountConfig:
    for item in accounts:
        if item.account_key == account_key:
            return item
    valid = ", ".join(item.account_key for item in accounts)
    raise typer.BadParameter(f"Unknown account_key {account_key!r}. Valid options: {valid}")


@app.command()
def auth(
    account_key: Annotated[str, typer.Argument(help="Configured account key (e.g. account_a).")],
) -> None:
    """Open a headed Chrome profile for manual login/verification."""
    settings = get_settings()
    configure_logging(settings.log_level)
    account = _resolve_account(account_key, settings.get_account_configs())

    if account.platform != Platform.CHATGPT:
        raise typer.BadParameter(f"Unsupported platform for auth: {account.platform.value}")

    collector = ChatGPTCollector(
        base_url=settings.chatgpt_base_url,
        headless=False,
        timeout_ms=settings.browser_timeout_ms,
        diagnostics_dir=settings.diagnostics_dir,
    )
    collector.authenticate(account)
    typer.echo(f"Authentication session closed for {account.account_key}.")


@app.command()
def collect(
    account: Annotated[
        str | None, typer.Option(help="Optional single account_key to collect.")
    ] = None,
    top_n: Annotated[
        int | None, typer.Option(min=1, max=50, help="Override top-N recent chats per account.")
    ] = None,
    headless: Annotated[
        bool | None, typer.Option(help="Override browser headless mode.")
    ] = None,
    full_refresh: Annotated[
        bool,
        typer.Option(
            "--full-refresh",
            help="Force full top-to-bottom scan instead of incremental anchor stop.",
        ),
    ] = False,
) -> None:
    """Collect top-N recent conversations from enabled accounts into SQLite."""
    settings = get_settings()
    configure_logging(settings.log_level)

    accounts = settings.get_account_configs()
    if account is not None:
        accounts = [_resolve_account(account, accounts)]

    effective_top_n = top_n if top_n is not None else settings.chatgpt_top_n_conversations
    effective_headless = headless if headless is not None else settings.chatgpt_headless

    engine = create_db_engine(settings.database_url)
    try:
        session_factory = create_session_factory(engine)
        collectors: dict[Platform, Collector] = {
            Platform.CHATGPT: ChatGPTCollector(
                base_url=settings.chatgpt_base_url,
                headless=effective_headless,
                timeout_ms=settings.browser_timeout_ms,
                diagnostics_dir=settings.diagnostics_dir,
                ignore_conversation_ids=settings.chatgpt_ignore_conversation_ids,
            )
        }
        service = CollectionService(session_factory=session_factory, collectors=collectors)
        summary = service.collect_accounts(
            accounts, top_n=effective_top_n, full_refresh=full_refresh
        )
    finally:
        engine.dispose()

    for item in summary.accounts:
        typer.echo(
            f"[{item.account_key}] status={item.status.value} "
            f"fetched={item.fetched_count} changed={item.new_or_changed_count} "
            f"unchanged={item.unchanged_count} incremental={item.incremental_count}"
        )
        if item.error_message:
            typer.echo(f"  error: {mask_secrets(item.error_message)}")
        if item.diagnostic_path:
            typer.echo(f"  diagnostics: {item.diagnostic_path}")

    if summary.has_failures:
        raise typer.Exit(code=1)


@app.command()
def process(
    limit: Annotated[
        int, typer.Option(min=1, max=500, help="Maximum pending jobs to process.")
    ] = 50,
    conversation_id: Annotated[
        str | None, typer.Option(help="Optional single internal conversation ID to process.")
    ] = None,
) -> None:
    """Process pending conversations into structured knowledge items."""
    settings = get_settings()
    configure_logging(settings.log_level)

    engine = create_db_engine(settings.database_url)
    try:
        session_factory = create_session_factory(engine)
        with create_ai_service(settings, session_factory=session_factory) as ai_service:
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
            summary = pipeline.process_pending_jobs(
                limit=limit, conversation_id=conversation_id
            )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    finally:
        engine.dispose()

    for item in summary.results:
        fallback_tag = " fallback=yes" if item.used_fallback else ""
        model_tag = f" model={item.model_used}" if item.model_used else ""
        typer.echo(
            f"[{item.conversation_id}] status={item.status.value} "
            f"items={item.items_created} enriched={item.items_enriched} "
            f"dup={item.items_skipped_duplicate}{model_tag}{fallback_tag}"
        )
        if item.error_message:
            typer.echo(f"  error: {mask_secrets(item.error_message)}")

    typer.echo(
        f"Summary | processed={summary.processed_count} skipped={summary.skipped_count} "
        f"deferred={summary.deferred_count} failed={summary.failed_count} "
        f"items_created={summary.items_created} items_enriched={summary.items_enriched}"
    )

    if summary.has_failures:
        raise typer.Exit(code=1)


@sync_app.command("sheets")
def sync_sheets(
    limit: Annotated[
        int, typer.Option(min=1, max=500, help="Maximum outbox sync jobs to process.")
    ] = 100,
    retry_failed: Annotated[
        bool,
        typer.Option(
            "--retry-failed",
            help="Include previously failed sync jobs alongside pending jobs.",
        ),
    ] = False,
) -> None:
    """Batch-sync pending knowledge items and System Status to Google Sheets."""
    settings = get_settings()
    configure_logging(settings.log_level)

    if not settings.google_sheets_enabled:
        typer.echo("Google Sheets sync is disabled (GOOGLE_SHEETS_ENABLED=false).")
        return

    engine = create_db_engine(settings.database_url)
    try:
        session_factory = create_session_factory(engine)
        with create_google_sheets_client(settings) as sheets_client:
            service = GoogleSheetsSyncService(
                session_factory=session_factory,
                client=sheets_client,
                timezone_name=settings.app_timezone,
            )
            summary = service.sync_pending_jobs(limit=limit, retry_failed=retry_failed)
    except SheetsSyncError as exc:
        typer.echo(f"Google Sheets sync error: {mask_secrets(str(exc))}")
        raise typer.Exit(code=1) from exc
    finally:
        engine.dispose()

    status_flag = "yes" if summary.status_tab_updated else "no"
    typer.echo(
        f"Sheets Sync | claimed={summary.jobs_claimed} succeeded={summary.jobs_succeeded} "
        f"failed={summary.jobs_failed} updated={summary.rows_updated} "
        f"appended={summary.rows_appended} status_tab={status_flag}"
    )
    if summary.error_message:
        typer.echo(f"  error: {mask_secrets(summary.error_message)}")
    if summary.has_failures:
        raise typer.Exit(code=1)


@run_app.command("daily")
def run_daily(
    skip_collect: Annotated[
        bool,
        typer.Option("--skip-collect", help="Skip browser collection and use local DB chats."),
    ] = False,
    skip_process: Annotated[
        bool,
        typer.Option("--skip-process", help="Skip AI extraction and deduplication stage."),
    ] = False,
    skip_sync: Annotated[
        bool,
        typer.Option("--skip-sync", help="Skip Google Sheets synchronization stage."),
    ] = False,
    full_refresh: Annotated[
        bool,
        typer.Option(
            "--full-refresh",
            help="Force full top-to-bottom chat scan instead of incremental anchor stop.",
        ),
    ] = False,
    headless: Annotated[
        bool | None,
        typer.Option(help="Override browser headless mode for the collection stage."),
    ] = None,
    process_limit: Annotated[
        int,
        typer.Option(min=1, max=500, help="Maximum queued conversations to process."),
    ] = 100,
    sync_limit: Annotated[
        int,
        typer.Option(min=1, max=500, help="Maximum outbox jobs to sync to Google Sheets."),
    ] = 200,
) -> None:
    """Run the full daily PKM pipeline (collect -> process -> sync) under a process lock."""
    settings = get_settings()
    configure_logging(settings.log_level)

    engine = create_db_engine(settings.database_url)
    try:
        session_factory = create_session_factory(engine)
        orchestrator = DailyRunOrchestrator(
            session_factory=session_factory,
            settings=settings,
            headless_override=headless,
        )
        report = orchestrator.run_daily(
            skip_collect=skip_collect,
            skip_process=skip_process,
            skip_sync=skip_sync,
            full_refresh=full_refresh,
            process_limit=process_limit,
            sync_limit=sync_limit,
        )
    except RunLockError as exc:
        typer.echo(f"Daily run skipped: {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        engine.dispose()

    typer.echo(f"Daily Run [{report.run_id}] status={report.status.value} | {report.summary_text}")
    if report.last_error:
        typer.echo(f"  issues: {mask_secrets(report.last_error)}")
    if report.has_failures:
        raise typer.Exit(code=1)


@retry_app.command("processing")
def retry_processing(
    limit: Annotated[
        int, typer.Option(min=1, max=500, help="Maximum failed jobs to re-queue and process.")
    ] = 50,
    include_deferred: Annotated[
        bool,
        typer.Option(
            "--include-deferred",
            help="Also re-queue jobs previously deferred due to daily AI token budgets.",
        ),
    ] = False,
) -> None:
    """Retry failed (and optionally deferred) conversation processing jobs."""
    settings = get_settings()
    configure_logging(settings.log_level)

    engine = create_db_engine(settings.database_url)
    try:
        session_factory = create_session_factory(engine)
        pipeline, close_ai = build_processing_pipeline(
            session_factory=session_factory,
            settings=settings,
        )
        try:
            report = retry_processing_jobs(
                session_factory=session_factory,
                pipeline=pipeline,
                limit=limit,
                include_deferred=include_deferred,
            )
        finally:
            close_ai()
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    finally:
        engine.dispose()

    if report.requeued_count == 0:
        typer.echo("No matching failed processing jobs to retry.")
        return

    summary = report.summary
    typer.echo(
        f"Retry Summary | requeued={report.requeued_count} processed={summary.processed_count} "
        f"skipped={summary.skipped_count} deferred={summary.deferred_count} "
        f"failed={summary.failed_count} items_created={summary.items_created} "
        f"items_enriched={summary.items_enriched}"
    )
    if summary.has_failures:
        raise typer.Exit(code=1)


@app.command()
def status() -> None:
    """Show last daily run, account collection health, queues, and daily AI token usage."""
    settings = get_settings()
    configure_logging(settings.log_level)

    engine = create_db_engine(settings.database_url)
    try:
        session_factory = create_session_factory(engine)
        report = load_system_status(session_factory, settings)
    finally:
        engine.dispose()

    typer.echo(format_system_status_report(report))

