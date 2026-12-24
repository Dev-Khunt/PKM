"""Integration tests for ProcessingPipeline end-to-end extraction, redaction, and failover."""

from pathlib import Path
from typing import Any

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select
from typer.testing import CliRunner

from pkm.ai.interfaces import AIProvider, AITokenUsage
from pkm.ai.prompts import EXTRACTION_PROMPT_VERSION, SCHEMA_VERSION
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.database.models.knowledge import KnowledgeItem, KnowledgeSource
from pkm.database.models.operations import AIUsage, Checkpoint, ProcessingJob, SyncJob
from pkm.database.models.sources import Message
from pkm.database.repositories import (
    AccountRepository,
    ConversationRepository,
    JobRepository,
    MessageInput,
)
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import (
    CollectionStatus,
    JobStatus,
    JobType,
    MessageRole,
    Platform,
    ProcessingStatus,
)
from pkm.domain.exceptions import AIDailyBudgetExceededError, AIRateLimitError
from pkm.main import app
from pkm.normalization import SecretRedactor, compute_message_hash, sha256_text
from pkm.processing import (
    EligibilityConfig,
    EligibilityFilter,
    KnowledgeExtractor,
    ProcessingPipeline,
)


class _RecordingProvider(AIProvider):
    def __init__(self, name: str, outcomes: list[dict[str, Any] | Exception]) -> None:
        self._name = name
        self._outcomes = list(outcomes)
        self._last_usage: AITokenUsage | None = None
        self.prompts: list[str] = []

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
        self.prompts.append(user_prompt)
        outcome = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(outcome, Exception):
            self._last_usage = None
            raise outcome
        self._last_usage = AITokenUsage(input_tokens=200, output_tokens=90)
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


def _seed_conversation(
    session_factory: Any,
    *,
    source_id: str,
    title: str,
    messages: list[tuple[MessageRole, str, str]],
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
            content_hash=sha256_text(f"{source_id}:{title}:{len(messages)}"),
            collection_status=CollectionStatus.COLLECTED,
        )
        conv_repo.replace_messages(
            conversation_id=conv.id,
            messages=[
                MessageInput(
                    role=role,
                    content=text,
                    sequence_number=idx,
                    source_message_id=msg_id,
                    content_hash=compute_message_hash(role, text),
                )
                for idx, (role, text, msg_id) in enumerate(messages)
            ],
        )
        JobRepository(session).create(
            job_type=JobType.EXTRACT_KNOWLEDGE,
            account_id=acc.id,
            conversation_id=conv.id,
        )
        return conv.id


def test_processing_pipeline_end_to_end_redaction_failover_skip_and_idempotency(
    tmp_path: Path,
) -> None:
    """Pipeline skips low-value/excluded chats, redacts secrets, fails over, and links sources."""
    db_url = _setup_db(tmp_path / "pipeline.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    raw_secret = "gsk_supersecretlivekey9876543210"

    try:
        # 1. Substantive technical chat containing a live secret (must be redacted before AI).
        conv_tech = _seed_conversation(
            session_factory,
            source_id="c-tech",
            title="JWT Authentication Design",
            messages=[
                (
                    MessageRole.USER,
                    f"How do JWTs work? My dev key is {raw_secret} for testing.",
                    "u-tech-1",
                ),
                (
                    MessageRole.ASSISTANT,
                    (
                        "JWTs encode signed claims in three Base64URL segments: header, payload, "
                        "and signature. Always keep signing keys out of source control."
                    ),
                    "a-tech-1",
                ),
            ],
        )
        # 2. Low-value greeting chat (must skip with zero AI calls).
        conv_greeting = _seed_conversation(
            session_factory,
            source_id="c-hi",
            title="Greeting",
            messages=[
                (MessageRole.USER, "Hello!", "u-hi-1"),
                (
                    MessageRole.ASSISTANT,
                    "Hi there! How can I assist you today with your questions or tasks?",
                    "a-hi-1",
                ),
            ],
        )
        # 3. Excluded private chat (must skip as SKIPPED_EXCLUDED with zero AI calls).
        conv_excluded = _seed_conversation(
            session_factory,
            source_id="c-priv",
            title="Tax Return Filing",
            messages=[
                (MessageRole.USER, "Please check my tax return numbers for this year.", "u-ex-1"),
                (
                    MessageRole.ASSISTANT,
                    "Here is a detailed review of deductions, taxable income, and schedules.",
                    "a-ex-1",
                ),
            ],
        )

        # Primary Groq hits 429 -> smoothly fails over to OpenRouter `z-ai/glm-5.3:free`.
        extraction_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Explains JWT structure and key hygiene.",
            },
            "knowledge_items": [
                {
                    "title": "JWT Structure and Signing",
                    "category": "Technical Knowledge",
                    "subcategory": "Backend Security",
                    "summary": "JWTs consist of signed header, payload, and signature segments.",
                    "detailed_explanation": (
                        "A JSON Web Token carries claims signed with a secret or private key so "
                        "services can verify integrity statelessly."
                    ),
                    "key_takeaways": ["Header + payload + signature", "Protect signing keys"],
                    "practical_applications": ["Stateless API auth"],
                    "knowledge_type": "concept",
                    "learning_status": "explored",
                    "confidence": 0.92,
                    "related_topics": ["OAuth2", "RBAC"],
                    "source_message_ids": ["u-tech-1", "a-tech-1"],
                    "evidence": ["JWTs encode signed claims in three Base64URL segments."],
                }
            ],
        }
        groq_prov = _RecordingProvider("groq", [AIRateLimitError("429", provider="groq")])
        openrouter_prov = _RecordingProvider("openrouter", [extraction_payload])

        ai_service = AIService(
            primary=AIProviderEndpoint(
                provider=groq_prov,
                model="openai/gpt-oss-120b",
                limiter=TokenBudgetLimiter(
                    provider_name="groq", tokens_per_minute=0, daily_token_budget=50_000
                ),
                retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
            ),
            fallback=AIProviderEndpoint(
                provider=openrouter_prov,
                model="z-ai/glm-5.3:free",
                limiter=TokenBudgetLimiter(
                    provider_name="openrouter", tokens_per_minute=0, daily_token_budget=100_000
                ),
                retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
            ),
            session_factory=session_factory,
            sleep=lambda _: None,
        )
        pipeline = ProcessingPipeline(
            session_factory=session_factory,
            ai_service=ai_service,
            eligibility_filter=EligibilityFilter(
                EligibilityConfig(exclusion_keywords=("tax return",))
            ),
            redactor=SecretRedactor(),
            extractor=KnowledgeExtractor(
                ai_service=ai_service, session_factory=session_factory
            ),
        )

        summary = pipeline.process_pending_jobs(limit=10)
        assert summary.processed_count == 1
        assert summary.skipped_count == 2
        assert summary.failed_count == 0
        assert summary.items_created == 1

        # Verify secret was redacted before hitting AI while raw DB stays intact!
        assert len(groq_prov.prompts) == 1
        assert len(openrouter_prov.prompts) == 1
        assert raw_secret not in groq_prov.prompts[0]
        assert "[REDACTED:GROQ_KEY]" in groq_prov.prompts[0]
        assert raw_secret not in openrouter_prov.prompts[0]

        with session_factory() as session:
            conv_repo = ConversationRepository(session)
            tech_row = conv_repo.get_by_id(conv_tech)
            greet_row = conv_repo.get_by_id(conv_greeting)
            excl_row = conv_repo.get_by_id(conv_excluded)
            assert tech_row is not None
            assert greet_row is not None
            assert excl_row is not None
            assert tech_row.processing_status == ProcessingStatus.PROCESSED.value
            assert greet_row.processing_status == ProcessingStatus.SKIPPED_LOW_VALUE.value
            assert excl_row.processing_status == ProcessingStatus.SKIPPED_EXCLUDED.value

            # Raw stored message still contains the original text unmodified.
            stored_u1 = session.scalar(
                select(Message).where(Message.source_message_id == "u-tech-1")
            )
            assert stored_u1 is not None
            assert raw_secret in stored_u1.content

            items = list(session.scalars(select(KnowledgeItem)))
            assert len(items) == 1
            assert items[0].schema_version == SCHEMA_VERSION
            assert items[0].prompt_version == EXTRACTION_PROMPT_VERSION
            assert items[0].model_used == "z-ai/glm-5.3:free"

            sources = list(session.scalars(select(KnowledgeSource)))
            assert len(sources) == 2
            assert all(src.message_id is not None for src in sources)

            sync_jobs = list(session.scalars(select(SyncJob)))
            assert len(sync_jobs) == 1
            assert sync_jobs[0].entity_id == items[0].id

            usage_rows = list(session.scalars(select(AIUsage)))
            assert len(usage_rows) == 2  # 1 failed Groq + 1 succeeded OpenRouter

            # Temporary extraction chunk checkpoint cleaned up after commit.
            assert list(session.scalars(select(Checkpoint))) == []

        # Re-processing the same conversation with identical output must be idempotent!
        re_summary = pipeline.process_pending_jobs(conversation_id=conv_tech)
        assert re_summary.processed_count == 1
        assert re_summary.items_created == 0
        assert re_summary.results[0].items_skipped_duplicate == 1

        with session_factory() as session:
            assert len(list(session.scalars(select(KnowledgeItem)))) == 1
            assert len(list(session.scalars(select(SyncJob)))) == 1
    finally:
        engine.dispose()


def test_processing_pipeline_defers_cleanly_when_all_budgets_exhausted(
    tmp_path: Path,
) -> None:
    """When AI budget is exhausted, conversation/job defer cleanly with zero data loss."""
    db_url = _setup_db(tmp_path / "defer.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        conv_id = _seed_conversation(
            session_factory,
            source_id="c-defer",
            title="PostgreSQL Indexing",
            messages=[
                (MessageRole.USER, "When should I choose a GIN index over B-tree?", "u-1"),
                (
                    MessageRole.ASSISTANT,
                    (
                        "Use B-tree for scalar equality and range queries, and use GIN for "
                        "composite values such as JSONB, arrays, and full-text search vectors."
                    ),
                    "a-1",
                ),
            ],
        )

        budget_fail = _RecordingProvider(
            "groq", [AIDailyBudgetExceededError("daily cap reached", provider="groq")]
        )
        ai_service = AIService(
            primary=AIProviderEndpoint(
                provider=budget_fail,
                model="openai/gpt-oss-120b",
                limiter=TokenBudgetLimiter(
                    provider_name="groq", tokens_per_minute=0, daily_token_budget=50_000
                ),
                retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
            ),
            session_factory=session_factory,
            sleep=lambda _: None,
        )
        pipeline = ProcessingPipeline(session_factory=session_factory, ai_service=ai_service)

        summary = pipeline.process_pending_jobs()
        assert summary.deferred_count == 1
        assert summary.has_failures is False

        with session_factory() as session:
            conv = ConversationRepository(session).get_by_id(conv_id)
            assert conv is not None
            assert conv.processing_status == ProcessingStatus.DEFERRED_BUDGET.value
            jobs = list(session.scalars(select(ProcessingJob)))
            assert len(jobs) == 1
            assert jobs[0].status == JobStatus.DEFERRED.value
    finally:
        engine.dispose()


def test_cli_process_help() -> None:
    """`pkm process --help` exits 0 and exposes --limit and --conversation-id."""
    runner = CliRunner()
    result = runner.invoke(app, ["process", "--help"])
    assert result.exit_code == 0
    assert "--limit" in result.stdout
    assert "--conversation-id" in result.stdout
