"""Chunk-level AI knowledge extraction with durable checkpointing and candidate merging."""

import json
import logging
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from pkm.ai.prompts.extraction import (
    EXTRACTION_PROMPT_VERSION,
    SCHEMA_VERSION,
    ExtractedKnowledgeCandidate,
    ExtractionResponse,
    KnowledgeCategory,
    build_extraction_prompt_with_aliases,
    build_extraction_system_prompt,
)
from pkm.ai.service import AIService
from pkm.database.repositories.operations import CheckpointRepository
from pkm.domain.enums import LearningStatus
from pkm.domain.models import NormalizedConversation
from pkm.knowledge.merge_service import compute_knowledge_content_hash
from pkm.normalization.hashing import compute_text_fingerprint
from pkm.processing.chunking import ConversationChunker

__all__ = [
    "EXTRACTION_CHUNK_CHECKPOINT_SCOPE",
    "ChunkExtractionOutcome",
    "ConversationExtractionResult",
    "KnowledgeExtractor",
    "compute_knowledge_content_hash",
    "merge_chunk_candidates",
]

logger = logging.getLogger(__name__)

EXTRACTION_CHUNK_CHECKPOINT_SCOPE = "extraction_chunk"

_LEARNING_STATUS_RANK: dict[LearningStatus, int] = {
    LearningStatus.EXPLORED: 0,
    LearningStatus.UNDERSTOOD: 1,
    LearningStatus.PRACTICED: 2,
    LearningStatus.MASTERED: 3,
}


def _union_ordered(first: Sequence[str], second: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for item in (*first, *second):
        cleaned = " ".join(item.strip().split())
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            merged.append(cleaned)
    return merged


def _merge_two_candidates(
    existing: ExtractedKnowledgeCandidate, incoming: ExtractedKnowledgeCandidate
) -> ExtractedKnowledgeCandidate:
    category = (
        existing.category
        if existing.category != KnowledgeCategory.OTHER
        else incoming.category
    )
    subcategory = existing.subcategory or incoming.subcategory
    summary = (
        incoming.summary
        if len(incoming.summary) > len(existing.summary)
        else existing.summary
    )
    detailed = (
        incoming.detailed_explanation
        if len(incoming.detailed_explanation) > len(existing.detailed_explanation)
        else existing.detailed_explanation
    )
    learning_status = (
        incoming.learning_status
        if _LEARNING_STATUS_RANK[incoming.learning_status]
        > _LEARNING_STATUS_RANK[existing.learning_status]
        else existing.learning_status
    )
    return ExtractedKnowledgeCandidate(
        title=existing.title,
        category=category,
        subcategory=subcategory,
        summary=summary,
        detailed_explanation=detailed,
        key_takeaways=_union_ordered(existing.key_takeaways, incoming.key_takeaways),
        practical_applications=_union_ordered(
            existing.practical_applications, incoming.practical_applications
        ),
        knowledge_type=existing.knowledge_type,
        learning_status=learning_status,
        confidence=max(existing.confidence, incoming.confidence),
        related_topics=_union_ordered(existing.related_topics, incoming.related_topics),
        source_message_ids=_union_ordered(
            existing.source_message_ids, incoming.source_message_ids
        ),
        evidence=_union_ordered(existing.evidence, incoming.evidence),
    )


def merge_chunk_candidates(
    candidates: Sequence[ExtractedKnowledgeCandidate],
) -> list[ExtractedKnowledgeCandidate]:
    """Merge duplicate topics extracted across multiple chunks of the same conversation."""
    ordered_keys: list[str] = []
    merged_by_key: dict[str, ExtractedKnowledgeCandidate] = {}

    for candidate in candidates:
        key = compute_text_fingerprint(candidate.title)
        if key not in merged_by_key:
            ordered_keys.append(key)
            merged_by_key[key] = candidate
        else:
            merged_by_key[key] = _merge_two_candidates(merged_by_key[key], candidate)

    return [merged_by_key[key] for key in ordered_keys]


def _resolve_candidate_aliases(
    items: Sequence[ExtractedKnowledgeCandidate], alias_map: dict[str, str]
) -> list[ExtractedKnowledgeCandidate]:
    """Expand compact prompt aliases (`m0`, `m1`) back to canonical message reference IDs."""
    if not alias_map:
        return list(items)
    resolved_items: list[ExtractedKnowledgeCandidate] = []
    for item in items:
        if not item.source_message_ids:
            resolved_items.append(item)
            continue
        mapped = _union_ordered(
            [alias_map.get(ref, ref) for ref in item.source_message_ids],
            (),
        )
        resolved_items.append(item.model_copy(update={"source_message_ids": mapped}))
    return resolved_items


class ChunkExtractionOutcome(BaseModel):
    """Serializable per-chunk extraction result persisted for mid-chat resumption."""

    model_config = ConfigDict(frozen=True)

    chunk_index: int = Field(ge=0)
    chunk_hash: str
    contains_durable_knowledge: bool
    reason: str
    items: list[ExtractedKnowledgeCandidate] = Field(default_factory=list)
    model_used: str
    provider_used: str
    used_fallback: bool = False


class ConversationExtractionResult(BaseModel):
    """Aggregated extraction output across all chunks of a conversation."""

    model_config = ConfigDict(frozen=True)

    contains_durable_knowledge: bool
    reason: str
    items: list[ExtractedKnowledgeCandidate] = Field(default_factory=list)
    schema_version: str = SCHEMA_VERSION
    prompt_version: str = EXTRACTION_PROMPT_VERSION
    model_used: str
    used_fallback: bool = False
    chunks_processed: int = Field(default=0, ge=0)
    chunks_resumed: int = Field(default=0, ge=0)


class KnowledgeExtractor:
    """Extract structured knowledge items from redacted conversations via AIService."""

    def __init__(
        self,
        *,
        ai_service: AIService,
        chunker: ConversationChunker | None = None,
        session_factory: sessionmaker[Session] | None = None,
    ) -> None:
        self._ai_service = ai_service
        self._chunker = chunker or ConversationChunker()
        self._session_factory = session_factory
        self._system_prompt = build_extraction_system_prompt()

    @staticmethod
    def checkpoint_key(conversation: NormalizedConversation) -> str | None:
        """Return the durable chunk checkpoint key for a persisted conversation."""
        if not conversation.conversation_id:
            return None
        return f"{conversation.conversation_id}:{conversation.content_hash}"

    def _load_chunk_checkpoint(
        self, scope_key: str | None
    ) -> dict[str, ChunkExtractionOutcome]:
        if scope_key is None or self._session_factory is None:
            return {}
        with self._session_factory() as session:
            row = CheckpointRepository(session).get(
                scope=EXTRACTION_CHUNK_CHECKPOINT_SCOPE,
                scope_key=scope_key,
            )
            if row is None:
                return {}
            try:
                raw = json.loads(row.checkpoint_value)
                if not isinstance(raw, dict):
                    return {}
                outcomes: dict[str, ChunkExtractionOutcome] = {}
                for chunk_hash, payload in raw.items():
                    outcomes[str(chunk_hash)] = ChunkExtractionOutcome.model_validate(payload)
                return outcomes
            except (ValueError, ValidationError):
                logger.warning("Ignoring corrupt extraction chunk checkpoint %s", scope_key)
                return {}

    def _save_chunk_checkpoint(
        self, scope_key: str | None, outcomes: dict[str, ChunkExtractionOutcome]
    ) -> None:
        if scope_key is None or self._session_factory is None:
            return
        serialized = json.dumps(
            {key: value.model_dump(mode="json") for key, value in outcomes.items()},
            ensure_ascii=False,
        )
        with self._session_factory() as session, session.begin():
            CheckpointRepository(session).upsert(
                scope=EXTRACTION_CHUNK_CHECKPOINT_SCOPE,
                scope_key=scope_key,
                checkpoint_value=serialized,
            )

    def extract(
        self,
        conversation: NormalizedConversation,
        *,
        job_id: str | None = None,
    ) -> ConversationExtractionResult:
        """Extract and merge knowledge items across all chunks of `conversation`."""
        chunks = self._chunker.chunk(conversation)
        if not chunks:
            return ConversationExtractionResult(
                contains_durable_knowledge=False,
                reason="Conversation has no messages after normalization.",
                items=[],
                model_used="",
            )

        scope_key = self.checkpoint_key(conversation)
        saved_outcomes = self._load_chunk_checkpoint(scope_key)
        ordered_outcomes: list[ChunkExtractionOutcome] = []
        chunks_processed = 0
        chunks_resumed = 0

        for chunk in chunks:
            cached = saved_outcomes.get(chunk.chunk_hash)
            if cached is not None:
                ordered_outcomes.append(cached)
                chunks_resumed += 1
                continue

            user_prompt, alias_map = build_extraction_prompt_with_aliases(chunk)
            ai_result = self._ai_service.generate_structured(
                operation="extract_knowledge",
                system_prompt=self._system_prompt,
                user_prompt=user_prompt,
                schema_model=ExtractionResponse,
                temperature=0.0,
                max_output_tokens=2_048,
                job_id=job_id,
            )
            payload = ai_result.data
            resolved_items = _resolve_candidate_aliases(payload.knowledge_items, alias_map)
            outcome = ChunkExtractionOutcome(
                chunk_index=chunk.chunk_index,
                chunk_hash=chunk.chunk_hash,
                contains_durable_knowledge=payload.conversation_assessment.contains_durable_knowledge,
                reason=payload.conversation_assessment.reason,
                items=resolved_items,
                model_used=ai_result.meta.model,
                provider_used=ai_result.meta.provider,
                used_fallback=ai_result.meta.used_fallback,
            )
            ordered_outcomes.append(outcome)
            saved_outcomes[chunk.chunk_hash] = outcome
            chunks_processed += 1
            self._save_chunk_checkpoint(scope_key, saved_outcomes)

        all_candidates = [item for outcome in ordered_outcomes for item in outcome.items]
        merged_items = merge_chunk_candidates(all_candidates)
        has_knowledge = bool(merged_items) or any(
            outcome.contains_durable_knowledge for outcome in ordered_outcomes
        )

        models_seen: list[str] = []
        for outcome in ordered_outcomes:
            if outcome.model_used and outcome.model_used not in models_seen:
                models_seen.append(outcome.model_used)
        model_used = ",".join(models_seen)[:128]
        used_fallback = any(outcome.used_fallback for outcome in ordered_outcomes)

        positive_reasons = [
            o.reason for o in ordered_outcomes if o.contains_durable_knowledge and o.reason
        ]
        reason = positive_reasons[0] if positive_reasons else ordered_outcomes[0].reason

        return ConversationExtractionResult(
            contains_durable_knowledge=has_knowledge,
            reason=reason,
            items=merged_items,
            schema_version=SCHEMA_VERSION,
            prompt_version=EXTRACTION_PROMPT_VERSION,
            model_used=model_used,
            used_fallback=used_fallback,
            chunks_processed=chunks_processed,
            chunks_resumed=chunks_resumed,
        )
