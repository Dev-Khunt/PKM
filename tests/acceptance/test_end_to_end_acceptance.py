"""Full end-to-end offline acceptance test matching PROJECT_SPEC.md Section 20.

Covers:
- Two accounts (account_a + account_b)
- Technical chat with embedded secrets (redacted before AI ever sees it)
- Non-technical durable knowledge chat
- Casual/short low-value chat (skipped with 0 AI calls)
- Long multi-chunk conversation (chunked, checkpointed, merged)
- Cross-account overlapping topic (enriched safely without duplicates)
- Google Sheets outage -> local data preserved -> outage recovery -> zero duplicates
- Full idempotency on subsequent daily runs
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select

from pkm.ai.interfaces import AIProvider, AITokenUsage
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.collectors.base import (
    AccountCollectionResult,
    CollectedConversation,
    CollectedMessage,
    Collector,
    StoredConversationAnchor,
    compute_conversation_hash,
)
from pkm.collectors.service import CollectionService
from pkm.config.settings import AccountConfig, Settings
from pkm.database.models.knowledge import KnowledgeItem
from pkm.database.models.operations import DailyRun, SyncJob
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import CollectionStatus, MessageRole, Platform, RunStatus, SyncStatus
from pkm.integrations.google_sheets.auth import StaticTokenProvider
from pkm.integrations.google_sheets.client import GoogleSheetsClient, SheetsRetryPolicy
from pkm.integrations.google_sheets.mapper import (
    KNOWLEDGE_BASE_HEADERS,
    KNOWLEDGE_BASE_TAB,
    SYSTEM_STATUS_TAB,
)
from pkm.integrations.google_sheets.sync_service import GoogleSheetsSyncService
from pkm.normalization.hashing import compute_message_hash
from pkm.normalization.redactor import SecretRedactor
from pkm.orchestration.daily_run import DailyRunOrchestrator
from pkm.orchestration.status import format_system_status_report, load_system_status
from pkm.processing.chunking import ChunkingConfig, ConversationChunker
from pkm.processing.extraction import KnowledgeExtractor
from pkm.processing.pipeline import ProcessingPipeline


class _FixtureCollector(Collector):
    """Deterministic multi-account offline collector returning realistic fixture chats."""

    def __init__(self, dataset: dict[str, list[CollectedConversation]]) -> None:
        self._dataset = dataset

    @property
    def platform(self) -> Platform:
        return Platform.CHATGPT

    def authenticate(self, account: AccountConfig) -> None:
        return None

    def collect_recent(
        self,
        account: AccountConfig,
        *,
        top_n: int = 5,
        known_conversations: dict[str, StoredConversationAnchor] | None = None,
    ) -> AccountCollectionResult:
        convs = self._dataset.get(account.account_key, [])[:top_n]
        return AccountCollectionResult(
            account_key=account.account_key,
            platform=self.platform,
            status=CollectionStatus.COLLECTED,
            conversations=convs,
        )


class _InspectingAIProvider(AIProvider):
    """Offline AI provider that asserts secrets never reach prompts and handles extract/merge."""

    def __init__(self, forbidden_secrets: list[str]) -> None:
        self._forbidden = forbidden_secrets
        self.extraction_calls = 0
        self.merge_calls = 0

    @property
    def provider_name(self) -> str:
        return "groq"

    @property
    def last_usage(self) -> AITokenUsage | None:
        return AITokenUsage(input_tokens=220, output_tokens=160)

    def _assert_no_secrets(self, text: str) -> None:
        for secret in self._forbidden:
            assert secret not in text, f"Raw secret leaked to AI prompt: {secret[:8]}..."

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
        self._assert_no_secrets(system_prompt)
        self._assert_no_secrets(user_prompt)

        # Distinguish merge calls from extraction calls via schema properties.
        schema_props = response_schema.get("properties", {})
        if "action" in schema_props and "target_knowledge_id" in schema_props:
            self.merge_calls += 1
            match = re.search(r"\b(know_[a-zA-Z0-9]+)\b", user_prompt)
            assert match is not None
            target_id = match.group(1)
            return {
                "action": "enrich_existing",
                "target_knowledge_id": target_id,
                "reason": "Follow-up adds partial index guidance to PostgreSQL indexing note.",
                "merged_title": "PostgreSQL B-Tree, GIN & Partial Indexes",
                "merged_summary": (
                    "Use B-Tree for scalar lookups, GIN for JSONB/arrays, "
                    "and partial indexes to keep hot-subset indexes small."
                ),
                "merged_detailed_explanation": (
                    "B-Tree handles equality and range queries efficiently, while GIN indexes "
                    "accelerate JSONB containment and full-text search. Adding a WHERE predicate "
                    "creates a partial index that reduces index size and write overhead."
                ),
                "additional_key_takeaways": [
                    "Use partial indexes with WHERE filters for skewed status columns",
                ],
                "additional_practical_applications": [
                    "Index active queue rows with WHERE status = 'pending'",
                ],
            }

        self.extraction_calls += 1
        if "PostgreSQL Partial" in user_prompt:
            return {
                "conversation_assessment": {
                    "contains_durable_knowledge": True,
                    "reason": "Actionable follow-up on PostgreSQL partial indexes.",
                },
                "knowledge_items": [
                    {
                        "title": "PostgreSQL Partial & GIN Indexes",
                        "category": "Programming & Software Engineering",
                        "subcategory": "Databases",
                        "knowledge_type": "comparison",
                        "summary": "Partial indexes reduce index footprint for filtered workloads.",
                        "detailed_explanation": (
                            "Partial indexes include a WHERE clause so PostgreSQL indexes only "
                            "relevant rows, improving cache hit rate and write throughput."
                        ),
                        "key_takeaways": [
                            "Use partial indexes with WHERE filters for skewed status columns"
                        ],
                        "practical_applications": [
                            "Index active queue rows with WHERE status = 'pending'"
                        ],
                        "learning_status": "practiced",
                        "confidence": 0.91,
                        "source_message_ids": ["m0", "m1"],
                    }
                ],
            }

        if "PostgreSQL Indexing" in user_prompt:
            return {
                "conversation_assessment": {
                    "contains_durable_knowledge": True,
                    "reason": "Reusable PostgreSQL index selection guidance.",
                },
                "knowledge_items": [
                    {
                        "title": "PostgreSQL B-Tree vs GIN Indexes",
                        "category": "Programming & Software Engineering",
                        "subcategory": "Databases",
                        "knowledge_type": "comparison",
                        "summary": "B-Tree fits scalar queries; GIN fits JSONB and full-text.",
                        "detailed_explanation": (
                            "B-Tree handles equality and range queries efficiently, while GIN "
                            "indexes accelerate JSONB containment and full-text search."
                        ),
                        "key_takeaways": [
                            "Prefer B-Tree for scalar equality and range queries",
                            "Use GIN with jsonb_path_ops for JSONB containment queries",
                        ],
                        "practical_applications": [
                            "Speed up JSONB metadata lookups in PostgreSQL"
                        ],
                        "learning_status": "understood",
                        "confidence": 0.89,
                        "source_message_ids": ["m0", "m1"],
                    }
                ],
            }

        if "Index Fund Asset Allocation" in user_prompt:
            return {
                "conversation_assessment": {
                    "contains_durable_knowledge": True,
                    "reason": "Durable non-technical personal finance framework.",
                },
                "knowledge_items": [
                    {
                        "title": "Core-Satellite Index Fund Rebalancing",
                        "category": "Finance & Investing",
                        "subcategory": "Asset Allocation",
                        "knowledge_type": "decision",
                        "summary": "Rebalance index allocations using threshold bands annually.",
                        "detailed_explanation": (
                            "Maintaining a low-cost index core with fixed equity/debt targets "
                            "and rebalancing when weights drift by more than 5% controls risk."
                        ),
                        "key_takeaways": [
                            "Keep expense ratios low in core broad-market index funds",
                            "Use 5% drift bands to avoid over-trading",
                        ],
                        "practical_applications": [
                            "Review portfolio weights once per year during tax planning"
                        ],
                        "learning_status": "understood",
                        "confidence": 0.88,
                        "source_message_ids": ["m0", "m1"],
                    }
                ],
            }

        # Multi-chunk distributed consensus conversation (same title across chunks merges cleanly).
        return {
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Deep technical consensus concepts across multiple chunks.",
            },
            "knowledge_items": [
                {
                    "title": "Raft Consensus Leader Election & Log Replication",
                    "category": "System Design & Architecture",
                    "subcategory": "Distributed Systems",
                    "knowledge_type": "concept",
                    "summary": "Raft splits consensus into leader election and log replication.",
                    "detailed_explanation": (
                        "Raft nodes start as followers, use randomized election timeouts to avoid "
                        "split votes, and commit entries once replicated to a quorum majority."
                    ),
                    "key_takeaways": [
                        "Randomized election timeouts prevent repeated split votes",
                        "Committed log entries require a strict quorum majority",
                    ],
                    "practical_applications": [
                        "Understand etcd and Consul leader failover behavior"
                    ],
                    "learning_status": "explored",
                    "confidence": 0.86,
                    "source_message_ids": ["m0"],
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


class _InMemorySheetsBackend:
    """Minimal Google Sheets API v4 HTTP simulator supporting outage toggling."""

    def __init__(self) -> None:
        self.tabs: dict[str, list[list[str]]] = {"Sheet1": []}
        self.outage = False
        self.append_calls = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _parse_range(self, range_a1: str) -> tuple[str, str]:
        tab_part, cell_part = range_a1.split("!", 1)
        tab_name = tab_part[1:-1].replace("''", "'") if tab_part.startswith("'") else tab_part
        return tab_name, cell_part

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.outage:
            return httpx.Response(
                503,
                json={"error": {"message": "Sheets API temporarily unavailable"}},
            )
        path = unquote(request.url.path)

        if request.method == "GET" and path.endswith("/values:batchGet"):
            value_ranges = []
            for rng in request.url.params.get_list("ranges"):
                tab_name, cell_part = self._parse_range(rng)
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
            return httpx.Response(
                200, json={"sheets": [{"properties": {"title": t}} for t in self.tabs]}
            )

        if request.method == "POST" and path.endswith(":batchUpdate") and "/values" not in path:
            body = json.loads(request.content.decode("utf-8"))
            for req in body.get("requests", []):
                title = req["addSheet"]["properties"]["title"]
                self.tabs.setdefault(title, [])
            return httpx.Response(200, json={"replies": [{} for _ in body.get("requests", [])]})

        if request.method == "POST" and path.endswith("/values:batchUpdate"):
            body = json.loads(request.content.decode("utf-8"))
            updated = 0
            for item in body.get("data", []):
                tab_name, cell_part = self._parse_range(item["range"])
                grid = self.tabs.setdefault(tab_name, [])
                match = re.match(r"^[A-Z]+(\d+):", cell_part)
                start_row = int(match.group(1)) if match else 1
                for offset, row in enumerate(item["values"]):
                    idx = (start_row - 1) + offset
                    while len(grid) <= idx:
                        grid.append([])
                    grid[idx] = [str(cell) for cell in row]
                    updated += 1
            return httpx.Response(200, json={"totalUpdatedRows": updated})

        if request.method == "POST" and path.endswith(":append"):
            self.append_calls += 1
            match = re.search(r"/values/(.+):append$", path)
            assert match is not None
            tab_name, _ = self._parse_range(match.group(1))
            rows = json.loads(request.content.decode("utf-8")).get("values", [])
            grid = self.tabs.setdefault(tab_name, [])
            for row in rows:
                grid.append([str(cell) for cell in row])
            return httpx.Response(200, json={"updates": {"updatedRows": len(rows)}})

        if request.method == "POST" and path.endswith(":clear"):
            match = re.search(r"/values/(.+):clear$", path)
            assert match is not None
            tab_name, _ = self._parse_range(match.group(1))
            self.tabs[tab_name] = []
            return httpx.Response(200, json={"clearedRange": match.group(1)})

        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})


def _make_conv(
    source_id: str, title: str, turns: list[tuple[MessageRole, str]]
) -> CollectedConversation:
    messages = [
        CollectedMessage(
            role=role,
            content=content,
            sequence_number=idx,
            content_hash=compute_message_hash(role.value, content),
        )
        for idx, (role, content) in enumerate(turns)
    ]
    return CollectedConversation(
        source_conversation_id=source_id,
        title=title,
        messages=messages,
        content_hash=compute_conversation_hash(title, messages),
    )


def test_full_v1_end_to_end_acceptance_idempotency_and_outage_recovery(tmp_path: Path) -> None:
    """Exercise all v1 stages end-to-end with two accounts, redaction, chunking, merge & outage."""
    db_path = tmp_path / "acceptance.db"
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")

    secret_groq = "gsk_acceptanceSecretKey1234567890abcd"
    secret_db_pw = "SuperSecretDbPass99!"
    secret_oauth = "ya29.a0AfH6SMAcceptanceOAuthToken987654321"

    long_paragraph_a = (
        "Raft divides distributed consensus into leader election, log replication, and safety. "
        "Each server is in one of three states: leader, follower, or candidate. "
    ) * 14
    long_paragraph_b = (
        "When a follower receives no heartbeat before its randomized election timeout expires, "
        "it increments its term, votes for itself, and sends RequestVote RPCs to peers. "
    ) * 14

    dataset: dict[str, list[CollectedConversation]] = {
        "account_a": [
            _make_conv(
                "a-tech-1",
                "PostgreSQL Indexing with Secrets",
                [
                    (
                        MessageRole.USER,
                        f"Using postgresql://dev:{secret_db_pw}@db:5432/app and {secret_groq}, "
                        "when should I choose B-Tree vs GIN indexes in PostgreSQL?",
                    ),
                    (
                        MessageRole.ASSISTANT,
                        "Use B-Tree for scalar equality and range queries. Use GIN with "
                        "jsonb_path_ops for JSONB containment and full-text search. "
                        f"Never commit OAuth tokens like {secret_oauth}.",
                    ),
                ],
            ),
            _make_conv(
                "a-nontech-1",
                "Index Fund Asset Allocation",
                [
                    (
                        MessageRole.USER,
                        "How should I structure a long-term index fund portfolio?",
                    ),
                    (
                        MessageRole.ASSISTANT,
                        "Start with a low-cost core-satellite allocation across broad equity "
                        "and debt index funds, and rebalance annually when weights drift 5%.",
                    ),
                ],
            ),
            _make_conv(
                "a-casual-1",
                "Quick Greeting",
                [
                    (MessageRole.USER, "Hey!"),
                    (MessageRole.ASSISTANT, "Hello!"),
                ],
            ),
            _make_conv(
                "a-long-1",
                "Distributed Systems Consensus Deep Dive",
                [
                    (
                        MessageRole.USER,
                        "Walk me through Raft leader election and log replication.",
                    ),
                    (MessageRole.ASSISTANT, long_paragraph_a),
                    (MessageRole.ASSISTANT, long_paragraph_b),
                ],
            ),
        ],
        "account_b": [
            _make_conv(
                "b-overlap-1",
                "PostgreSQL Partial & GIN Indexes Follow-up",
                [
                    (
                        MessageRole.USER,
                        "How do partial indexes complement B-Tree and GIN in PostgreSQL?",
                    ),
                    (
                        MessageRole.ASSISTANT,
                        "Adding a WHERE clause creates a partial index that indexes only "
                        "active subset rows, cutting storage size and write amplification.",
                    ),
                ],
            ),
        ],
    }

    settings = Settings(
        database_url=db_url,
        app_timezone="Asia/Kolkata",
        google_sheets_enabled=True,
        google_sheets_spreadsheet_id="acceptance_sheet_id",
        chatgpt_top_n_conversations=10,
        chunk_max_tokens=300,
    )
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    ai_provider = _InspectingAIProvider([secret_groq, secret_db_pw, secret_oauth])
    sheets_backend = _InMemorySheetsBackend()

    try:
        collector = _FixtureCollector(dataset)
        collection_service = CollectionService(
            session_factory=session_factory,
            collectors={Platform.CHATGPT: collector},
        )
        ai_service = AIService(
            primary=AIProviderEndpoint(
                provider=ai_provider,
                model="mock-groq",
                limiter=TokenBudgetLimiter(
                    provider_name="groq",
                    tokens_per_minute=200_000,
                    daily_token_budget=200_000,
                ),
                retry_policy=RetryPolicy(max_retries=0),
            ),
            session_factory=session_factory,
        )
        pipeline = ProcessingPipeline(
            session_factory=session_factory,
            ai_service=ai_service,
            redactor=SecretRedactor(),
            extractor=KnowledgeExtractor(
                ai_service=ai_service,
                chunker=ConversationChunker(ChunkingConfig(max_chunk_tokens=300)),
                session_factory=session_factory,
            ),
        )

        def run_collect(full_refresh: bool) -> Any:
            return collection_service.collect_accounts(
                settings.get_account_configs(),
                top_n=settings.chatgpt_top_n_conversations,
                full_refresh=full_refresh,
            )

        def run_process(limit: int) -> Any:
            return pipeline.process_pending_jobs(limit=limit)

        def run_sync(limit: int, retry_failed: bool) -> Any:
            with GoogleSheetsClient(
                spreadsheet_id="acceptance_sheet_id",
                token_provider=StaticTokenProvider(),
                transport=sheets_backend.transport(),
                retry_policy=SheetsRetryPolicy(max_retries=0),
                sleep=lambda _: None,
            ) as client:
                sync_service = GoogleSheetsSyncService(
                    session_factory=session_factory,
                    client=client,
                    timezone_name="Asia/Kolkata",
                )
                return sync_service.sync_pending_jobs(limit=limit, retry_failed=retry_failed)

        orchestrator = DailyRunOrchestrator(
            session_factory=session_factory,
            settings=settings,
            lock_path=tmp_path / "acceptance.lock",
            collect_runner=run_collect,
            process_runner=run_process,
            sync_runner=run_sync,
        )

        # RUN 1: Simulated Google Sheets outage during first full daily run.
        sheets_backend.outage = True
        run_1 = orchestrator.run_daily()
        assert run_1.status == RunStatus.PARTIAL
        assert run_1.collected_count == 5
        assert run_1.processed_count == 4  # 4 durable chats processed; 1 casual skipped
        assert run_1.processing is not None
        assert run_1.processing.skipped_count == 1
        assert run_1.processing.items_created == 3  # 3 unique notes (4th enriched item 1!)
        assert run_1.processing.items_enriched == 1
        assert ai_provider.merge_calls == 1
        assert ai_provider.extraction_calls >= 5  # Multi-chunk conversation split into 2+ chunks

        with session_factory() as session:
            items = list(session.scalars(select(KnowledgeItem)))
            assert len(items) == 3
            sync_jobs = list(session.scalars(select(SyncJob)))
            assert len(sync_jobs) == 3
            assert all(j.status == SyncStatus.FAILED.value for j in sync_jobs)

        # RUN 2: Sheets recovers -> unchanged chats spend 0 AI calls, failed outbox syncs cleanly.
        prev_extract_calls = ai_provider.extraction_calls
        prev_merge_calls = ai_provider.merge_calls
        sheets_backend.outage = False
        run_2 = orchestrator.run_daily()

        assert run_2.status == RunStatus.SUCCEEDED
        assert ai_provider.extraction_calls == prev_extract_calls
        assert ai_provider.merge_calls == prev_merge_calls
        assert run_2.synced_count == 3

        kb_rows = sheets_backend.tabs[KNOWLEDGE_BASE_TAB]
        assert kb_rows[0] == list(KNOWLEDGE_BASE_HEADERS)
        assert len(kb_rows) == 4  # 1 header + 3 unique items, zero duplicates

        pg_rows = [row for row in kb_rows[1:] if "PostgreSQL" in row[3]]
        assert len(pg_rows) == 1
        assert pg_rows[0][3] == "PostgreSQL B-Tree, GIN & Partial Indexes"
        assert pg_rows[0][13] == "account_a, account_b"
        assert "PostgreSQL Indexing with Secrets" in pg_rows[0][14]
        assert "PostgreSQL Partial & GIN Indexes Follow-up" in pg_rows[0][14]
        # Verify no raw secret leaked into the spreadsheet either.
        all_sheet_text = "\n".join(" ".join(r) for r in kb_rows)
        assert secret_groq not in all_sheet_text
        assert secret_db_pw not in all_sheet_text
        assert secret_oauth not in all_sheet_text
        assert SYSTEM_STATUS_TAB in sheets_backend.tabs

        # RUN 3: Complete idempotency check -> 0 AI calls, 0 new rows, still 3 items total.
        prev_appends = sheets_backend.append_calls
        run_3 = orchestrator.run_daily()
        assert run_3.status == RunStatus.SUCCEEDED
        assert run_3.synced_count == 0
        assert ai_provider.extraction_calls == prev_extract_calls
        assert sheets_backend.append_calls == prev_appends
        assert len(sheets_backend.tabs[KNOWLEDGE_BASE_TAB]) == 4

        with session_factory() as session:
            runs = list(session.scalars(select(DailyRun)))
            assert len(runs) == 3

        status_text = format_system_status_report(load_system_status(session_factory, settings))
        assert "Last Daily Run : succeeded" in status_text
        assert "Knowledge Base : 3 active items" in status_text
    finally:
        engine.dispose()
