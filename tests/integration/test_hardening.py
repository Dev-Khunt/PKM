"""Phase 9 hardening tests: backup/restore drills, failover stress, and redaction audit."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import httpx
import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select

from pkm.ai.providers.groq_provider import GroqProvider
from pkm.ai.providers.openrouter_provider import OpenRouterProvider
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.database.backup import (
    backup_sqlite_db,
    restore_sqlite_backup,
    verify_sqlite_backup,
)
from pkm.database.models.knowledge import KnowledgeItem
from pkm.database.models.operations import ProcessingJob
from pkm.database.repositories.accounts import AccountRepository
from pkm.database.repositories.conversations import ConversationRepository, MessageInput
from pkm.database.repositories.knowledge import KnowledgeRepository
from pkm.database.repositories.operations import JobRepository
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import (
    CollectionStatus,
    JobStatus,
    JobType,
    KnowledgeType,
    LearningStatus,
    MessageRole,
    Platform,
    ProcessingStatus,
)
from pkm.normalization.hashing import compute_message_hash
from pkm.normalization.redactor import SecretRedactor
from pkm.processing.chunking import ChunkingConfig, ConversationChunker
from pkm.processing.extraction import KnowledgeExtractor
from pkm.processing.pipeline import ProcessingPipeline


def test_backup_verification_retention_and_disaster_recovery_restore(tmp_path: Path) -> None:
    """Verify integrity checks, retention pruning, corrupt backup rejection, and full restore."""
    db_path = tmp_path / "live" / "pkm.db"
    db_url = f"sqlite:///{db_path}"
    backup_dir = tmp_path / "backups"

    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session, session.begin():
            acc = AccountRepository(session).upsert(
                account_key="account_a",
                platform=Platform.CHATGPT,
                display_name="ChatGPT Account A",
            )
            conv, _ = ConversationRepository(session).upsert_conversation(
                account_id=acc.id,
                source_conversation_id="conv-dr-1",
                title="SQLite Backup Drill",
                content_hash="dr_hash_1",
                collection_status=CollectionStatus.COLLECTED,
            )
            know_repo = KnowledgeRepository(session)
            item = know_repo.create_item(
                title="Online SQLite Backups",
                category="Programming & Software Engineering",
                subcategory="Databases",
                knowledge_type=KnowledgeType.PROCEDURE,
                summary="Use sqlite3.Connection.backup() and PRAGMA integrity_check.",
                detailed_explanation="Online backup safely copies WAL-mode databases.",
                key_takeaways=["Verify integrity before trusting backups"],
                practical_applications=["Run before risky upgrades"],
                learning_status=LearningStatus.PRACTICED,
                confidence=0.95,
                content_hash="know_dr_1",
                schema_version="1.0",
                prompt_version="extract_v1",
                model_used="groq/openai/gpt-oss-120b",
            )
            know_repo.link_source(
                knowledge_item_id=item.id,
                conversation_id=conv.id,
                source_role=MessageRole.ASSISTANT,
            )
            saved_item_id = item.id

        # Create 4 rapid backups with keep_latest=2 -> oldest 2 pruned cleanly.
        created_backups = [
            backup_sqlite_db(db_url, backup_dir, keep_latest=2) for _ in range(4)
        ]
        latest_backup = created_backups[-1]
        remaining = sorted(backup_dir.glob("pkm_*.db"))
        assert len(remaining) == 2
        assert latest_backup in remaining
        assert verify_sqlite_backup(latest_backup) is True

        if os.name == "posix":
            assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(latest_backup.stat().st_mode) == 0o600
    finally:
        engine.dispose()

    # Corrupt backup must be rejected before touching live DB.
    corrupt_backup = tmp_path / "corrupt.db"
    corrupt_backup.write_bytes(b"not a valid sqlite database payload")
    assert verify_sqlite_backup(corrupt_backup) is False
    with pytest.raises(ValueError, match="Refusing to restore invalid or corrupt"):
        restore_sqlite_backup(corrupt_backup, db_url)

    # Simulate disaster: corrupt the live DB file completely, then recover from verified backup.
    db_path.write_bytes(b"CORRUPTED_LIVE_DB_BYTES")
    assert verify_sqlite_backup(db_path) is False

    restored_path = restore_sqlite_backup(latest_backup, db_url)
    assert restored_path == db_path
    assert verify_sqlite_backup(db_path) is True
    if os.name == "posix":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    # Confirm 100% of data recovered cleanly.
    restored_engine = create_db_engine(db_url)
    restored_factory = create_session_factory(restored_engine)
    try:
        with restored_factory() as session:
            item_after = session.get(KnowledgeItem, saved_item_id)
            assert item_after is not None
            assert item_after.title == "Online SQLite Backups"
    finally:
        restored_engine.dispose()


def test_rate_limit_failover_chunk_resume_and_dual_budget_deferral(tmp_path: Path) -> None:
    """Verify Groq 429 failover to free OpenRouter, chunk resume, and dual-cap deferral."""
    db_path = tmp_path / "stress.db"
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)

    groq_calls = {"count": 0}
    openrouter_calls = {"count": 0}

    def groq_handler(_request: httpx.Request) -> httpx.Response:
        groq_calls["count"] += 1
        if groq_calls["count"] == 1:
            content = json.dumps(
                {
                    "conversation_assessment": {
                        "contains_durable_knowledge": True,
                        "reason": "Chunk 1 technical note.",
                    },
                    "knowledge_items": [
                        {
                            "title": "Token Bucket Rate Limiting",
                            "category": "System Design & Architecture",
                            "subcategory": "Resilience",
                            "knowledge_type": "concept",
                            "summary": "Token buckets pace bursts smoothly under TPM limits.",
                            "detailed_explanation": (
                                "A sliding or token-bucket rate limiter enforces sustained "
                                "throughput while permitting bounded short bursts."
                            ),
                            "key_takeaways": ["Track tokens proactively before HTTP calls"],
                            "practical_applications": ["Prevent 429 errors on free AI tiers"],
                            "learning_status": "practiced",
                            "confidence": 0.9,
                            "source_message_ids": ["m0"],
                        }
                    ],
                }
            )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 400},
                },
            )
        # Subsequent Groq calls hit 429 rate limits -> trigger smooth OpenRouter fallback.
        return httpx.Response(
            429,
            headers={"Retry-After": "1"},
            json={"error": {"message": "Rate limit exceeded"}},
        )

    def openrouter_handler(_request: httpx.Request) -> httpx.Response:
        openrouter_calls["count"] += 1
        content = json.dumps(
            {
                "conversation_assessment": {
                    "contains_durable_knowledge": True,
                    "reason": "Chunk 2 fallback extraction.",
                },
                "knowledge_items": [
                    {
                        "title": "Token Bucket Rate Limiting",
                        "category": "System Design & Architecture",
                        "subcategory": "Resilience",
                        "knowledge_type": "concept",
                        "summary": "Fallback adds jittered backoff guidance.",
                        "detailed_explanation": (
                            "Combine proactive pacing with bounded exponential backoff and "
                            "jitter so retries do not synchronize into thundering herds."
                        ),
                        "key_takeaways": ["Add jitter to exponential retry delays"],
                        "practical_applications": ["Resilient multi-provider AI clients"],
                        "learning_status": "practiced",
                        "confidence": 0.92,
                        "source_message_ids": ["m0"],
                    }
                ],
            }
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 1_200, "completion_tokens": 1_000},
            },
        )

    try:
        with session_factory() as session, session.begin():
            acc = AccountRepository(session).upsert(
                account_key="account_a",
                platform=Platform.CHATGPT,
                display_name="ChatGPT Account A",
            )
            conv_repo = ConversationRepository(session)
            job_repo = JobRepository(session)

            # Conversation 1: multi-chunk chat that starts on Groq and fails over to OpenRouter.
            c1, _ = conv_repo.upsert_conversation(
                account_id=acc.id,
                source_conversation_id="stress-1",
                title="Rate Limiter Design",
                content_hash="sh1",
                collection_status=CollectionStatus.COLLECTED,
            )
            conv_repo.replace_messages(
                conversation_id=c1.id,
                messages=[
                    MessageInput(
                        role=MessageRole.USER,
                        content="Explain token bucket rate limiting and jittered backoff.",
                        sequence_number=0,
                        content_hash=compute_message_hash("user", "u0"),
                    ),
                    MessageInput(
                        role=MessageRole.ASSISTANT,
                        content=("Token bucket pacing prevents 429 throttling under strict TPM. ")
                        * 14,
                        sequence_number=1,
                        content_hash=compute_message_hash("assistant", "a1"),
                    ),
                    MessageInput(
                        role=MessageRole.ASSISTANT,
                        content=("Bounded exponential backoff with jitter avoids retry storms. ")
                        * 14,
                        sequence_number=2,
                        content_hash=compute_message_hash("assistant", "a2"),
                    ),
                ],
            )
            job_1 = job_repo.create(
                job_type=JobType.EXTRACT_KNOWLEDGE,
                account_id=acc.id,
                conversation_id=c1.id,
            )

            # Conversation 2: runs after both daily budgets are exhausted -> cleanly DEFERRED.
            c2, _ = conv_repo.upsert_conversation(
                account_id=acc.id,
                source_conversation_id="stress-2",
                title="Second Queued Chat",
                content_hash="sh2",
                collection_status=CollectionStatus.COLLECTED,
            )
            conv_repo.replace_messages(
                conversation_id=c2.id,
                messages=[
                    MessageInput(
                        role=MessageRole.USER,
                        content="Explain circuit breakers in distributed systems thoroughly.",
                        sequence_number=0,
                        content_hash=compute_message_hash("user", "u2"),
                    ),
                    MessageInput(
                        role=MessageRole.ASSISTANT,
                        content=(
                            "Circuit breakers stop cascading failures by opening when downstream "
                            "error rates exceed a threshold and probing in half-open state."
                        ),
                        sequence_number=1,
                        content_hash=compute_message_hash("assistant", "a2b"),
                    ),
                ],
            )
            job_2 = job_repo.create(
                job_type=JobType.EXTRACT_KNOWLEDGE,
                account_id=acc.id,
                conversation_id=c2.id,
            )
            job_1_id = job_1.id
            job_2_id = job_2.id

        groq_provider = GroqProvider(
            api_key="gsk_test_mock_key_1234567890",
            transport=httpx.MockTransport(groq_handler),
        )
        openrouter_provider = OpenRouterProvider(
            api_key="sk-or-v1-test_mock_key_1234567890",
            transport=httpx.MockTransport(openrouter_handler),
        )
        # Tight daily budgets: Conv 1 finishes via Groq->OpenRouter failover, then Conv 2 defers.
        ai_service = AIService(
            primary=AIProviderEndpoint(
                provider=groq_provider,
                model="openai/gpt-oss-120b",
                limiter=TokenBudgetLimiter(
                    provider_name="groq",
                    tokens_per_minute=50_000,
                    daily_token_budget=4_200,
                ),
                retry_policy=RetryPolicy(max_retries=0),
            ),
            fallback=AIProviderEndpoint(
                provider=openrouter_provider,
                model="z-ai/glm-5.3:free",
                limiter=TokenBudgetLimiter(
                    provider_name="openrouter",
                    tokens_per_minute=50_000,
                    daily_token_budget=4_200,
                ),
                retry_policy=RetryPolicy(max_retries=0),
            ),
            cooldown_seconds=60.0,
            session_factory=session_factory,
            sleep=lambda _: None,
        )
        try:
            pipeline = ProcessingPipeline(
                session_factory=session_factory,
                ai_service=ai_service,
                extractor=KnowledgeExtractor(
                    ai_service=ai_service,
                    chunker=ConversationChunker(
                        ChunkingConfig(max_chunk_tokens=360, overlap_messages=0)
                    ),
                    session_factory=session_factory,
                ),
            )
            summary = pipeline.process_pending_jobs(limit=10)
        finally:
            ai_service.close()

        assert summary.processed_count == 1
        assert summary.deferred_count == 1
        assert summary.failed_count == 0
        assert groq_calls["count"] >= 2
        assert openrouter_calls["count"] >= 1

        with session_factory() as session:
            j1 = session.get(ProcessingJob, job_1_id)
            j2 = session.get(ProcessingJob, job_2_id)
            assert j1 is not None and j1.status == JobStatus.SUCCEEDED.value
            assert j2 is not None and j2.status == JobStatus.DEFERRED.value
            assert len(list(session.scalars(select(KnowledgeItem)))) == 1
            assert summary.results[0].used_fallback is True
            assert summary.results[1].status == ProcessingStatus.DEFERRED_BUDGET
    finally:
        engine.dispose()


def test_redaction_tuning_for_oauth_query_params_and_zero_false_positives() -> None:
    """Audit real-world secret formats while confirming developer code stays intact."""
    redactor = SecretRedactor()

    url_snippet = "https://api.example.com/v1/export?api_key=RealSecretValue9876&format=json"
    url_res = redactor.redact_text(url_snippet)
    assert url_res.was_redacted is True
    assert "RealSecretValue9876" not in url_res.text
    assert "&format=json" in url_res.text

    env_snippet = (
        "REFRESH_TOKEN=rt_live_9876543210abcdef\n"
        "SIGNING_SECRET=whsec_realSigningSecret12345\n"
        "GOOGLE_TOKEN=ya29.a0AfH6SMRealGoogleOAuthAccessToken123456"
    )
    env_res = redactor.redact_text(env_snippet)
    assert "rt_live_9876543210abcdef" not in env_res.text
    assert "whsec_realSigningSecret12345" not in env_res.text
    assert "ya29." not in env_res.text
    assert "[REDACTED:GOOGLE_OAUTH_TOKEN]" in env_res.text

    safe_developer_code = (
        'uuid = "550e8400-e29b-41d4-a716-446655440000"\n'
        'sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"\n'
        'api_key = "your_api_key_here"\n'
        'password = "${DB_PASSWORD}"\n'
        "SELECT id, title FROM knowledge_items WHERE is_archived = 0;"
    )
    safe_res = redactor.redact_text(safe_developer_code)
    assert safe_res.was_redacted is False
    assert safe_res.text == safe_developer_code
