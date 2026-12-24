"""Integration tests for cross-conversation deduplication, safe enrichment, and failover."""

from pathlib import Path
from typing import Any

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select

from pkm.ai.interfaces import AIProvider, AITokenUsage
from pkm.ai.prompts import SCHEMA_VERSION
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.database.models.knowledge import KnowledgeItem, KnowledgeSource
from pkm.database.models.operations import SyncJob
from pkm.database.repositories import (
    AccountRepository,
    ConversationRepository,
    JobRepository,
    MessageInput,
)
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import (
    CollectionStatus,
    JobType,
    LearningStatus,
    MessageRole,
    Platform,
)
from pkm.domain.exceptions import AIRateLimitError
from pkm.normalization import compute_message_hash, sha256_text
from pkm.processing import ProcessingPipeline


class _OperationRoutingProvider(AIProvider):
    """Scripted AIProvider dispatching structured outcomes in FIFO order per call."""

    def __init__(self, name: str, outcomes: list[dict[str, Any] | Exception]) -> None:
        self._name = name
        self._outcomes = list(outcomes)
        self._last_usage: AITokenUsage | None = None
        self.user_prompts: list[str] = []

    @property
    def provider_name(self) -> str:
        return self._name

    @property
    def last_usage(self) -> AITokenUsage | None:
        return self._last_usage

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
        self.user_prompts.append(user_prompt)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            self._last_usage = None
            raise outcome
        self._last_usage = AITokenUsage(input_tokens=180, output_tokens=75)
        return outcome

    def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> str:
        raise NotImplementedError


def _setup_db(db_path: Path) -> str:
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")
    return db_url


def _seed_chat(
    session_factory: Any,
    *,
    source_id: str,
    title: str,
    user_text: str,
    assistant_text: str,
) -> str:
    with session_factory() as session, session.begin():
        acc = AccountRepository(session).upsert(
            account_key="account_a",
            platform=Platform.CHATGPT,
            display_name="Account A",
        )
        conv_repo = ConversationRepository(session)
        conv, _ = conv_repo.upsert_conversation(
            account_id=acc.id,
            source_conversation_id=source_id,
            title=title,
            content_hash=sha256_text(f"{source_id}:{user_text}:{assistant_text}"),
            collection_status=CollectionStatus.COLLECTED,
        )
        conv_repo.replace_messages(
            conversation_id=conv.id,
            messages=[
                MessageInput(
                    role=MessageRole.USER,
                    content=user_text,
                    sequence_number=0,
                    source_message_id=f"{source_id}-u0",
                    content_hash=compute_message_hash(MessageRole.USER, user_text),
                ),
                MessageInput(
                    role=MessageRole.ASSISTANT,
                    content=assistant_text,
                    sequence_number=1,
                    source_message_id=f"{source_id}-a1",
                    content_hash=compute_message_hash(MessageRole.ASSISTANT, assistant_text),
                ),
            ],
        )
        JobRepository(session).create(
            job_type=JobType.EXTRACT_KNOWLEDGE,
            account_id=acc.id,
            conversation_id=conv.id,
        )
        return conv.id


def test_cross_conversation_enrichment_dedup_sync_outbox_and_merge_failover(
    tmp_path: Path,
) -> None:
    """Overlapping topics enrich stably, distinct topics skip merge AI, duplicates link sources."""
    db_url = _setup_db(tmp_path / "dedup_merge.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        # Chat 1: Initial SQLite WAL note.
        conv_1 = _seed_chat(
            session_factory,
            source_id="c1",
            title="SQLite WAL Basics",
            user_text="How does SQLite WAL mode improve concurrency for local apps?",
            assistant_text=(
                "SQLite WAL mode writes changes to an append-only WAL file so concurrent "
                "readers do not block writers and writes remain crash-safe."
            ),
        )
        # Chat 2: Distinct unrelated Docker note (should trigger 0 merge AI calls!).
        _seed_chat(
            session_factory,
            source_id="c2",
            title="Docker Multi-Stage Builds",
            user_text="Why use multi-stage Dockerfiles for Python services?",
            assistant_text=(
                "Multi-stage Docker builds separate build toolchains from runtime layers so "
                "final production images stay small and reduce attack surface."
            ),
        )

        extract_wal_1: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Core SQLite concurrency concept.",
            },
            "knowledge_items": [
                {
                    "title": "SQLite WAL Mode",
                    "category": "Technical Knowledge",
                    "subcategory": "Databases",
                    "summary": "WAL mode lets SQLite readers run concurrently with writers.",
                    "detailed_explanation": (
                        "Write-Ahead Logging records mutations in a separate WAL file instead of "
                        "overwriting main pages immediately, preventing reader/writer contention."
                    ),
                    "key_takeaways": ["Concurrent readers with one writer"],
                    "practical_applications": ["Local-first CLI databases"],
                    "knowledge_type": "concept",
                    "learning_status": "explored",
                    "confidence": 0.85,
                    "source_message_ids": ["c1-a1"],
                    "evidence": ["WAL mode writes changes to an append-only WAL file."],
                }
            ],
        }
        extract_docker: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Reusable container optimization pattern.",
            },
            "knowledge_items": [
                {
                    "title": "Docker Multi-Stage Builds",
                    "category": "Technical Knowledge",
                    "subcategory": "Containers",
                    "summary": "Separate build and runtime stages to shrink container images.",
                    "detailed_explanation": (
                        "Multi-stage Dockerfiles compile dependencies in a builder stage and copy "
                        "only runtime artifacts into a minimal final image."
                    ),
                    "key_takeaways": ["Smaller runtime images"],
                    "practical_applications": ["Production Python containers"],
                    "knowledge_type": "procedure",
                    "learning_status": "explored",
                    "confidence": 0.9,
                    "source_message_ids": ["c2-a1"],
                    "evidence": ["Separates build toolchains from runtime layers."],
                }
            ],
        }

        primary_1 = _OperationRoutingProvider("groq", [extract_wal_1, extract_docker])
        ai_service_1 = AIService(
            primary=AIProviderEndpoint(
                provider=primary_1,
                model="openai/gpt-oss-120b",
                limiter=TokenBudgetLimiter(
                    provider_name="groq", tokens_per_minute=0, daily_token_budget=100_000
                ),
                retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
            ),
            sleep=lambda _: None,
        )
        pipeline_1 = ProcessingPipeline(session_factory=session_factory, ai_service=ai_service_1)

        s1 = pipeline_1.process_pending_jobs(limit=10)
        assert s1.processed_count == 2
        assert s1.items_created == 2
        assert s1.items_enriched == 0
        # Exactly 2 AI calls total (extract Chat 1 + extract Chat 2; ZERO merge AI calls!).
        assert len(primary_1.user_prompts) == 2

        with session_factory() as session:
            wal_item = session.scalar(
                select(KnowledgeItem).where(KnowledgeItem.title == "SQLite WAL Mode")
            )
            assert wal_item is not None
            wal_id = wal_item.id
            wal_first_captured = wal_item.first_captured_at

        # Chat 3: Follow-up on SQLite WAL backups & checkpointing -> enriches existing wal_id!
        # Simulate Groq hitting 429 on the merge call -> OpenRouter `z-ai/glm-5.3:free` completes!
        conv_3 = _seed_chat(
            session_factory,
            source_id="c3",
            title="SQLite WAL Backups and Checkpoints",
            user_text="I practiced backing up WAL SQLite DBs with sqlite3.Connection.backup().",
            assistant_text=(
                "Always back up WAL-mode SQLite databases using sqlite3.Connection.backup() "
                "rather than raw file copy so unflushed WAL frames are included safely."
            ),
        )
        extract_wal_followup: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Adds WAL online backup practice.",
            },
            "knowledge_items": [
                {
                    "title": "SQLite WAL Mode Backups",
                    "category": "Technical Knowledge",
                    "subcategory": "Databases",
                    "summary": "Use sqlite3.Connection.backup() to back up WAL databases safely.",
                    "detailed_explanation": (
                        "Never copy a live WAL-mode SQLite file with cp; use "
                        "sqlite3.Connection.backup() to capture unflushed WAL frames safely."
                    ),
                    "key_takeaways": ["Use sqlite3.Connection.backup() for online backups"],
                    "practical_applications": ["Automated daily backups"],
                    "knowledge_type": "concept",
                    "learning_status": "practiced",
                    "confidence": 0.94,
                    "source_message_ids": ["c3-a1"],
                    "evidence": ["Use sqlite3.Connection.backup() rather than raw file copy."],
                }
            ],
        }
        merge_enrich_response: dict[str, Any] = {
            "action": "enrich_existing",
            "target_knowledge_id": wal_id,
            "reason": "Same SQLite WAL topic with genuinely new online backup best practices.",
            "merged_summary": (
                "SQLite WAL mode enables concurrent reads/writes and requires "
                "sqlite3.Connection.backup() for safe online backups."
            ),
            "merged_detailed_explanation": (
                "Write-Ahead Logging records mutations in a separate WAL file instead of "
                "overwriting main pages immediately, preventing reader/writer contention. "
                "Because active writes live in the WAL file, always back up live WAL databases "
                "using sqlite3.Connection.backup() rather than raw file copies."
            ),
            "additional_key_takeaways": ["Never raw-copy an active WAL SQLite file"],
            "additional_practical_applications": ["Safe cron/systemd SQLite backups"],
        }

        primary_2 = _OperationRoutingProvider(
            "groq",
            [
                extract_wal_followup,  # Extraction succeeds on Groq
                AIRateLimitError("429 on merge", provider="groq"),  # Merge hits 429 -> fallback!
            ],
        )
        fallback_2 = _OperationRoutingProvider("openrouter", [merge_enrich_response])
        ai_service_2 = AIService(
            primary=AIProviderEndpoint(
                provider=primary_2,
                model="openai/gpt-oss-120b",
                limiter=TokenBudgetLimiter(
                    provider_name="groq", tokens_per_minute=0, daily_token_budget=100_000
                ),
                retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
            ),
            fallback=AIProviderEndpoint(
                provider=fallback_2,
                model="z-ai/glm-5.3:free",
                limiter=TokenBudgetLimiter(
                    provider_name="openrouter", tokens_per_minute=0, daily_token_budget=100_000
                ),
                retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
            ),
            session_factory=session_factory,
            sleep=lambda _: None,
        )
        pipeline_2 = ProcessingPipeline(session_factory=session_factory, ai_service=ai_service_2)
        s2 = pipeline_2.process_pending_jobs(limit=10)

        assert s2.processed_count == 1
        assert s2.items_created == 0
        assert s2.items_enriched == 1
        assert s2.results[0].used_fallback is True

        # Chat 4: Pure semantic duplicate of WAL note -> skip_duplicate still links Chat 4 source!
        conv_4 = _seed_chat(
            session_factory,
            source_id="c4",
            title="Quick WAL Recap",
            user_text="Remind me what SQLite WAL mode does again.",
            assistant_text=(
                "SQLite WAL mode appends writes to a WAL file for concurrent reads and safe "
                "online backups via Connection.backup()."
            ),
        )
        extract_wal_dup: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Recap of WAL mode.",
            },
            "knowledge_items": [
                {
                    "title": "SQLite WAL Mode Recap",
                    "category": "Technical Knowledge",
                    "subcategory": "Databases",
                    "summary": "WAL mode lets SQLite readers and writers run together.",
                    "detailed_explanation": "WAL appends writes to a WAL file.",
                    "source_message_ids": ["c4-a1"],
                }
            ],
        }
        merge_skip_response: dict[str, Any] = {
            "action": "skip_duplicate",
            "target_knowledge_id": wal_id,
            "reason": "Existing note already covers all these details thoroughly.",
        }
        primary_3 = _OperationRoutingProvider("groq", [extract_wal_dup, merge_skip_response])
        ai_service_3 = AIService(
            primary=AIProviderEndpoint(
                provider=primary_3,
                model="openai/gpt-oss-120b",
                limiter=TokenBudgetLimiter(
                    provider_name="groq", tokens_per_minute=0, daily_token_budget=100_000
                ),
                retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
            ),
            sleep=lambda _: None,
        )
        pipeline_3 = ProcessingPipeline(session_factory=session_factory, ai_service=ai_service_3)
        s3 = pipeline_3.process_pending_jobs(limit=10)

        assert s3.processed_count == 1
        assert s3.items_created == 0
        assert s3.items_enriched == 0
        assert s3.results[0].items_skipped_duplicate == 1

        with session_factory() as session:
            all_items = list(session.scalars(select(KnowledgeItem)))
            assert len(all_items) == 2  # Still only WAL + Docker!

            wal_updated = session.get(KnowledgeItem, wal_id)
            assert wal_updated is not None
            assert wal_updated.first_captured_at == wal_first_captured
            assert wal_updated.learning_status == LearningStatus.PRACTICED.value
            assert wal_updated.confidence == 0.94
            assert "sqlite3.Connection.backup()" in wal_updated.detailed_explanation
            assert "Concurrent readers with one writer" in wal_updated.key_takeaways
            assert "Never raw-copy an active WAL SQLite file" in wal_updated.key_takeaways

            # All 3 WAL conversations (c1, c3, c4) linked to the same stable KnowledgeItem ID!
            wal_sources = list(
                session.scalars(
                    select(KnowledgeSource).where(KnowledgeSource.knowledge_item_id == wal_id)
                )
            )
            assert {src.conversation_id for src in wal_sources} == {conv_1, conv_3, conv_4}

            # Sync outbox deduplicated pending UPSERT jobs (1 for WAL, 1 for Docker)!
            pending_syncs = list(session.scalars(select(SyncJob)))
            assert len(pending_syncs) == 2
            assert {job.entity_id for job in pending_syncs} == {item.id for item in all_items}
    finally:
        engine.dispose()
