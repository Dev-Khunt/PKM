"""Knowledge management services for safe enrichment and transactional persistence."""

from pkm.knowledge.merge_service import (
    CandidateMatch,
    ExistingKnowledgeSummary,
    KnowledgeMergeService,
    MergedKnowledgeUpdate,
    compute_item_fields_hash,
    compute_knowledge_content_hash,
)
from pkm.knowledge.service import (
    CandidateFinder,
    KnowledgePersistOutcome,
    KnowledgeService,
)

__all__ = [
    "CandidateFinder",
    "CandidateMatch",
    "ExistingKnowledgeSummary",
    "KnowledgeMergeService",
    "KnowledgePersistOutcome",
    "KnowledgeService",
    "MergedKnowledgeUpdate",
    "compute_item_fields_hash",
    "compute_knowledge_content_hash",
]
