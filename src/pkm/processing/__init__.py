"""Conversation eligibility filtering, chunking, AI extraction, and processing pipeline."""

from pkm.processing.chunking import (
    ChunkingConfig,
    ConversationChunk,
    ConversationChunker,
    estimate_tokens,
)
from pkm.processing.deduplication import (
    DeduplicationConfig,
    KnowledgeDeduplicator,
)
from pkm.processing.eligibility import (
    EligibilityConfig,
    EligibilityDecision,
    EligibilityFilter,
)
from pkm.processing.extraction import (
    EXTRACTION_CHUNK_CHECKPOINT_SCOPE,
    ChunkExtractionOutcome,
    ConversationExtractionResult,
    KnowledgeExtractor,
    compute_knowledge_content_hash,
    merge_chunk_candidates,
)
from pkm.processing.pipeline import (
    ConversationProcessResult,
    ProcessingPipeline,
    ProcessingRunSummary,
)

__all__ = [
    "EXTRACTION_CHUNK_CHECKPOINT_SCOPE",
    "ChunkExtractionOutcome",
    "ChunkingConfig",
    "ConversationChunk",
    "ConversationChunker",
    "ConversationExtractionResult",
    "ConversationProcessResult",
    "DeduplicationConfig",
    "EligibilityConfig",
    "EligibilityDecision",
    "EligibilityFilter",
    "KnowledgeDeduplicator",
    "KnowledgeExtractor",
    "ProcessingPipeline",
    "ProcessingRunSummary",
    "compute_knowledge_content_hash",
    "estimate_tokens",
    "merge_chunk_candidates",
]
