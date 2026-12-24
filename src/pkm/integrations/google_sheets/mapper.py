"""Row mapping, formula-injection sanitization, and status formatting for Google Sheets."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from pkm.database.repositories.accounts import AccountCollectionOverview

KNOWLEDGE_BASE_TAB = "Knowledge Base"
SYSTEM_STATUS_TAB = "System Status"

KNOWLEDGE_BASE_HEADERS: tuple[str, ...] = (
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

# Safety margin below Google Sheets' hard 50,000 character per-cell limit.
MAX_CELL_CHARS = 49_500
_TRUNCATION_SUFFIX = "\n...[truncated]"
_FORMULA_TRIGGER_CHARS = frozenset({"=", "+", "-", "@"})
_CONTROL_FORMULA_PREFIXES = ("\t", "\r")


def quote_sheet_range(tab_name: str, a1_range: str) -> str:
    """Format an A1 range with safely single-quoted sheet tab name."""
    escaped = tab_name.replace("'", "''")
    return f"'{escaped}'!{a1_range}"


def sanitize_sheet_cell(value: str, *, max_chars: int = MAX_CELL_CHARS) -> str:
    """Neutralize spreadsheet formula injection and clamp cell size within Sheets API limits."""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    if not normalized:
        return ""

    needs_quote = normalized.startswith(_CONTROL_FORMULA_PREFIXES)
    if not needs_quote:
        stripped = normalized.lstrip(" ")
        if stripped and stripped[0] in _FORMULA_TRIGGER_CHARS:
            needs_quote = True

    effective_limit = max(max_chars - (1 if needs_quote else 0), 0)
    if len(normalized) > effective_limit:
        if effective_limit > len(_TRUNCATION_SUFFIX):
            cutoff = effective_limit - len(_TRUNCATION_SUFFIX)
            normalized = normalized[:cutoff] + _TRUNCATION_SUFFIX
        else:
            normalized = normalized[:effective_limit]

    if needs_quote:
        return f"'{normalized}"
    return normalized


def format_timestamp_for_sheet(dt: datetime | None, timezone_name: str) -> str:
    """Convert a UTC/aware datetime to the configured display timezone."""
    if dt is None:
        return ""
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    local_dt = aware.astimezone(ZoneInfo(timezone_name))
    return local_dt.strftime("%Y-%m-%d %H:%M:%S")


def format_bullet_list(items: Sequence[str]) -> str:
    """Render string lists using Unicode bullets so items never trigger leading `-` formulas."""
    cleaned = [item.strip() for item in items if item and item.strip()]
    if not cleaned:
        return ""
    return "\n".join(f"\u2022 {item}" for item in cleaned)


@dataclass(frozen=True, slots=True)
class KnowledgeSheetRecord:
    """Detached knowledge item snapshot ready for Google Sheets row serialization."""

    id: str
    first_captured_at: datetime
    last_updated_at: datetime
    title: str
    category: str
    subcategory: str | None
    knowledge_type: str
    summary: str
    detailed_explanation: str
    key_takeaways: tuple[str, ...]
    practical_applications: tuple[str, ...]
    learning_status: str
    confidence: float
    source_accounts: tuple[str, ...]
    source_conversations: tuple[str, ...]
    related_topics: tuple[str, ...] = ()
    schema_version: str = "1.0"
    is_archived: bool = False


def map_knowledge_record_to_row(
    record: KnowledgeSheetRecord, *, timezone_name: str = "Asia/Kolkata"
) -> list[str]:
    """Map a KnowledgeSheetRecord to the exact 17-column Knowledge Base row schema."""
    raw_cells = [
        record.id,
        format_timestamp_for_sheet(record.first_captured_at, timezone_name),
        format_timestamp_for_sheet(record.last_updated_at, timezone_name),
        record.title,
        record.category,
        record.subcategory or "",
        record.knowledge_type,
        record.summary,
        record.detailed_explanation,
        format_bullet_list(record.key_takeaways),
        format_bullet_list(record.practical_applications),
        record.learning_status,
        f"{record.confidence:.2f}",
        ", ".join(record.source_accounts),
        "; ".join(record.source_conversations),
        ", ".join(record.related_topics),
        record.schema_version,
    ]
    return [sanitize_sheet_cell(cell) for cell in raw_cells]


@dataclass(frozen=True, slots=True)
class SystemStatusSnapshot:
    """Operational metrics rendered into the Google Sheets `System Status` tab."""

    synced_at: datetime
    timezone_name: str
    total_active_knowledge_items: int
    last_sync_status: str
    last_sync_updated_rows: int
    last_sync_appended_rows: int
    last_sync_failed_jobs: int
    processing_job_counts: dict[str, int]
    sync_job_counts: dict[str, int]
    daily_tokens_by_provider: dict[str, int]
    accounts: tuple[AccountCollectionOverview, ...]
    last_daily_run_status: str | None = None
    last_daily_run_at: datetime | None = None


def build_system_status_rows(snapshot: SystemStatusSnapshot) -> list[list[str]]:
    """Build sanitized rows for the `System Status` operational overview tab."""
    tz = snapshot.timezone_name
    proc_pending = snapshot.processing_job_counts.get("pending", 0)
    proc_deferred = snapshot.processing_job_counts.get("deferred", 0)
    proc_failed = snapshot.processing_job_counts.get("failed", 0)
    sync_pending = snapshot.sync_job_counts.get("pending", 0)
    sync_failed = snapshot.sync_job_counts.get("failed", 0)
    sync_succeeded = snapshot.sync_job_counts.get("succeeded", 0)

    if snapshot.daily_tokens_by_provider:
        token_summary = ", ".join(
            f"{provider}: {tokens:,}"
            for provider, tokens in sorted(snapshot.daily_tokens_by_provider.items())
        )
    else:
        token_summary = "0"

    last_run_value = (
        f"{snapshot.last_daily_run_status} "
        f"({format_timestamp_for_sheet(snapshot.last_daily_run_at, tz)})"
        if snapshot.last_daily_run_status
        else "none"
    )

    rows: list[list[str]] = [
        ["Metric", "Value", "Details", "", "", ""],
        [
            "Last Sheets Sync",
            format_timestamp_for_sheet(snapshot.synced_at, tz),
            f"Timezone: {tz}",
            "",
            "",
            "",
        ],
        [
            "Last Sync Outcome",
            snapshot.last_sync_status,
            (
                f"updated={snapshot.last_sync_updated_rows}, "
                f"appended={snapshot.last_sync_appended_rows}, "
                f"failed_jobs={snapshot.last_sync_failed_jobs}"
            ),
            "",
            "",
            "",
        ],
        [
            "Active Knowledge Items",
            str(snapshot.total_active_knowledge_items),
            "Stored in local SQLite source of truth",
            "",
            "",
            "",
        ],
        [
            "Processing Queue",
            f"pending={proc_pending}, deferred={proc_deferred}, failed={proc_failed}",
            "Conversation extraction jobs",
            "",
            "",
            "",
        ],
        [
            "Sheets Sync Queue",
            f"pending={sync_pending}, failed={sync_failed}, succeeded={sync_succeeded}",
            "Transactional outbox status",
            "",
            "",
            "",
        ],
        [
            "Daily AI Tokens (UTC Day)",
            token_summary,
            "Sum of input + output tokens per provider",
            "",
            "",
            "",
        ],
        [
            "Last Daily Run",
            last_run_value,
            "Scheduled or manual `pkm run daily`",
            "",
            "",
            "",
        ],
        ["", "", "", "", "", ""],
        [
            "Account Key",
            "Platform",
            "Enabled",
            "Conversations",
            "Last Collected",
            "Last Status",
        ],
    ]

    if not snapshot.accounts:
        rows.append(["(none)", "", "", "0", "", "never_collected"])
    else:
        for account in snapshot.accounts:
            rows.append(
                [
                    account.account_key,
                    account.platform,
                    "yes" if account.enabled else "no",
                    str(account.conversation_count),
                    format_timestamp_for_sheet(account.last_collected_at, tz),
                    account.last_collection_status or "never_collected",
                ]
            )

    return [[sanitize_sheet_cell(cell) for cell in row] for row in rows]
