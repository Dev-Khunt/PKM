"""Versioned AI prompts and structured output schemas."""

from pkm.ai.prompts.extraction import (
    EXTRACTION_PROMPT_VERSION,
    SCHEMA_VERSION,
    ConversationAssessment,
    ExtractedKnowledgeCandidate,
    ExtractionResponse,
    KnowledgeCategory,
    build_extraction_prompt_with_aliases,
    build_extraction_system_prompt,
    build_extraction_user_prompt,
    normalize_category,
)
from pkm.ai.prompts.merge import (
    MERGE_PROMPT_VERSION,
    MergeAction,
    MergeDecisionResponse,
    build_merge_system_prompt,
    build_merge_user_prompt,
)
from pkm.ai.prompts.relevance import (
    RELEVANCE_PROMPT_VERSION,
    RelevanceAssessment,
    build_relevance_system_prompt,
    build_relevance_user_prompt,
)

__all__ = [
    "EXTRACTION_PROMPT_VERSION",
    "MERGE_PROMPT_VERSION",
    "RELEVANCE_PROMPT_VERSION",
    "SCHEMA_VERSION",
    "ConversationAssessment",
    "ExtractedKnowledgeCandidate",
    "ExtractionResponse",
    "KnowledgeCategory",
    "MergeAction",
    "MergeDecisionResponse",
    "RelevanceAssessment",
    "build_extraction_prompt_with_aliases",
    "build_extraction_system_prompt",
    "build_extraction_user_prompt",
    "build_merge_system_prompt",
    "build_merge_user_prompt",
    "build_relevance_system_prompt",
    "build_relevance_user_prompt",
    "normalize_category",
]
