"""Unit tests for extraction prompts, schemas, chunk merging, and checkpoint resumption."""

from pathlib import Path
from typing import Any

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from pkm.ai.interfaces import AIProvider, AITokenUsage
from pkm.ai.prompts import (
    EXTRACTION_PROMPT_VERSION,
    SCHEMA_VERSION,
    ExtractedKnowledgeCandidate,
    ExtractionResponse,
    KnowledgeCategory,
    build_extraction_prompt_with_aliases,
    build_extraction_system_prompt,
    build_relevance_user_prompt,
    normalize_category,
)
from pkm.ai.rate_limiter import TokenBudgetLimiter
from pkm.ai.retry import RetryPolicy
from pkm.ai.service import AIProviderEndpoint, AIService
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import KnowledgeType, LearningStatus, MessageRole
from pkm.domain.exceptions import AIDailyBudgetExceededError
from pkm.normalization import RawMessageInput, normalize_conversation
from pkm.processing import (
    ChunkingConfig,
    ConversationChunker,
    KnowledgeExtractor,
    compute_knowledge_content_hash,
    merge_chunk_candidates,
)


class _ScriptedAIProvider(AIProvider):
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
        self._last_usage = AITokenUsage(input_tokens=150, output_tokens=80)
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


def _make_service(provider: AIProvider, *, model: str = "openai/gpt-oss-120b") -> AIService:
    return AIService(
        primary=AIProviderEndpoint(
            provider=provider,
            model=model,
            limiter=TokenBudgetLimiter(
                provider_name=provider.provider_name,
                tokens_per_minute=0,
                daily_token_budget=0,
            ),
            retry_policy=RetryPolicy(max_retries=0, base_delay_seconds=0.0),
        ),
        sleep=lambda _: None,
    )


def test_extraction_schema_normalizes_categories_types_and_prompts() -> None:
    """Categories/enums coerce cleanly and prompts include message IDs and version metadata."""
    assert normalize_category("technical knowledge") == KnowledgeCategory.TECHNICAL_KNOWLEDGE
    assert normalize_category("Unknown Custom Bucket") == KnowledgeCategory.OTHER

    parsed = ExtractionResponse.model_validate(
        {
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Explains WAL mode.",
            },
            "knowledge_items": [
                {
                    "title": "  SQLite WAL Mode  ",
                    "category": "technical knowledge",
                    "subcategory": "  Databases ",
                    "summary": "Enables concurrent reads and writes.",
                    "detailed_explanation": "WAL appends writes to a separate log file.",
                    "key_takeaways": ["Concurrent readers", "concurrent readers", ""],
                    "practical_applications": ["Local desktop apps"],
                    "knowledge_type": "problem-solution",
                    "learning_status": "UNDERSTOOD",
                    "confidence": 0.9,
                    "source_message_ids": ["m1", "m2"],
                    "evidence": ["WAL mode avoids reader locks."],
                }
            ],
        }
    )

    assert parsed.schema_version == SCHEMA_VERSION
    item = parsed.knowledge_items[0]
    assert item.title == "SQLite WAL Mode"
    assert item.category == KnowledgeCategory.TECHNICAL_KNOWLEDGE
    assert item.subcategory == "Databases"
    assert item.knowledge_type == KnowledgeType.PROBLEM_SOLUTION
    assert item.learning_status == LearningStatus.UNDERSTOOD
    assert item.key_takeaways == ["Concurrent readers"]

    sys_prompt = build_extraction_system_prompt()
    assert EXTRACTION_PROMPT_VERSION in sys_prompt
    assert KnowledgeCategory.FINANCE_INVESTMENT.value in sys_prompt

    conv = normalize_conversation(
        title="SQLite Concurrency",
        messages=[
            RawMessageInput(
                role=MessageRole.USER, content="How does WAL work?", source_message_id="u1"
            ),
            RawMessageInput(
                role=MessageRole.ASSISTANT,
                content="WAL writes changes to an append-only log file.",
                source_message_id="a1",
            ),
        ],
    )
    chunks = ConversationChunker().chunk(conv)
    user_prompt, alias_map = build_extraction_prompt_with_aliases(chunks[0])
    assert "[m0|user]" in user_prompt
    assert "[m1|assistant]" in user_prompt
    assert alias_map == {"m0": "u1", "m1": "a1"}
    assert "Title: SQLite Concurrency" in build_relevance_user_prompt(conv)


def test_merge_chunk_candidates_combines_duplicate_topics_safely() -> None:
    """Duplicate topics across chunks merge without losing detail or provenance."""
    c1 = ExtractedKnowledgeCandidate(
        title="Tailscale Mesh VPN",
        category=KnowledgeCategory.OTHER,
        summary="Short summary.",
        detailed_explanation="Short detail.",
        key_takeaways=["Uses WireGuard"],
        practical_applications=["Home lab SSH"],
        learning_status=LearningStatus.EXPLORED,
        confidence=0.72,
        source_message_ids=["m1"],
        evidence=["Tailscale wraps WireGuard."],
    )
    c2 = ExtractedKnowledgeCandidate(
        title="tailscale mesh vpn!",
        category=KnowledgeCategory.TECHNICAL_KNOWLEDGE,
        subcategory="Networking",
        summary="Longer summary covering NAT traversal and WireGuard.",
        detailed_explanation=(
            "Tailscale creates a peer-to-peer WireGuard mesh network with automatic key "
            "distribution and NAT traversal."
        ),
        key_takeaways=["Uses WireGuard", "Automatic NAT traversal"],
        practical_applications=["Private database access"],
        learning_status=LearningStatus.PRACTICED,
        confidence=0.91,
        source_message_ids=["m4"],
        evidence=["Configured tailscale up on Ubuntu."],
    )

    merged = merge_chunk_candidates([c1, c2])
    assert len(merged) == 1
    item = merged[0]
    assert item.category == KnowledgeCategory.TECHNICAL_KNOWLEDGE
    assert item.subcategory == "Networking"
    assert "NAT traversal" in item.detailed_explanation
    assert item.key_takeaways == ["Uses WireGuard", "Automatic NAT traversal"]
    assert item.practical_applications == ["Home lab SSH", "Private database access"]
    assert item.source_message_ids == ["m1", "m4"]
    assert item.learning_status == LearningStatus.PRACTICED
    assert item.confidence == 0.91
    assert len(compute_knowledge_content_hash(item)) == 64


def test_knowledge_extractor_resumes_from_chunk_checkpoint_after_budget_interruption(
    tmp_path: Path,
) -> None:
    """Interrupting on chunk 2 saves chunk 1 checkpoint and resumes directly at chunk 2."""
    db_url = f"sqlite:///{tmp_path / 'extract_ckpt.db'}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        conv = normalize_conversation(
            title="Distributed Caching",
            conversation_id="conv_resume_1",
            messages=[
                RawMessageInput(
                    role=MessageRole.USER if i % 2 == 0 else MessageRole.ASSISTANT,
                    content=f"Turn {i}: " + ("caching consistency pattern " * 25),
                    source_message_id=f"m-{i}",
                )
                for i in range(6)
            ],
        )
        chunker = ConversationChunker(
            ChunkingConfig(max_chunk_tokens=320, carry_forward_max_chars=120)
        )
        assert len(chunker.chunk(conv)) >= 2

        chunk_1_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Explains cache-aside.",
            },
            "knowledge_items": [
                {
                    "title": "Cache-Aside Pattern",
                    "category": "Technical Knowledge",
                    "summary": "Read from cache, populate on miss.",
                    "detailed_explanation": "Application checks cache first and loads DB on miss.",
                    "source_message_ids": ["m0"],
                }
            ],
        }
        chunk_rest_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "conversation_assessment": {
                "contains_durable_knowledge": True,
                "reason": "Explains TTL jitter.",
            },
            "knowledge_items": [
                {
                    "title": "Cache Stampede Prevention",
                    "category": "Technical Knowledge",
                    "summary": "Add randomized TTL jitter.",
                    "detailed_explanation": "Jitter spreads expiration times to prevent DB spikes.",
                    "source_message_ids": ["m-4", "m-5"],
                }
            ],
        }

        # Run 1: chunk 1 succeeds, chunk 2 hits daily budget error.
        provider_run1 = _ScriptedAIProvider(
            "groq",
            [
                chunk_1_payload,
                AIDailyBudgetExceededError("budget hit", provider="groq"),
            ],
        )
        extractor_run1 = KnowledgeExtractor(
            ai_service=_make_service(provider_run1),
            chunker=chunker,
            session_factory=session_factory,
        )
        with pytest.raises(AIDailyBudgetExceededError):
            extractor_run1.extract(conv)
        assert len(provider_run1.user_prompts) == 2

        # Run 2: resumes chunk 1 from checkpoint and only calls AI for remaining chunks!
        total_chunks = len(chunker.chunk(conv))
        provider_run2 = _ScriptedAIProvider(
            "openrouter",
            [chunk_rest_payload for _ in range(total_chunks - 1)],
        )
        extractor_run2 = KnowledgeExtractor(
            ai_service=_make_service(provider_run2, model="z-ai/glm-5.3:free"),
            chunker=chunker,
            session_factory=session_factory,
        )
        result = extractor_run2.extract(conv)

        assert result.chunks_resumed == 1
        assert result.chunks_processed == total_chunks - 1
        assert len(provider_run2.user_prompts) == total_chunks - 1
        assert {item.title for item in result.items} == {
            "Cache-Aside Pattern",
            "Cache Stampede Prevention",
        }
        cache_aside = next(i for i in result.items if i.title == "Cache-Aside Pattern")
        assert cache_aside.source_message_ids == ["m-0"]
        assert result.model_used == "openai/gpt-oss-120b,z-ai/glm-5.3:free"
    finally:
        engine.dispose()
