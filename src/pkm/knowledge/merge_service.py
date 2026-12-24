"""Non-destructive knowledge enrichment and canonical knowledge hashing."""

import json
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from pkm.ai.prompts.extraction import (
    ExtractedKnowledgeCandidate,
    KnowledgeCategory,
    normalize_category,
)
from pkm.ai.prompts.merge import MergeDecisionResponse
from pkm.domain.enums import KnowledgeType, LearningStatus
from pkm.normalization.hashing import compute_text_fingerprint, sha256_text

_LEARNING_STATUS_RANK: dict[LearningStatus, int] = {
    LearningStatus.EXPLORED: 0,
    LearningStatus.UNDERSTOOD: 1,
    LearningStatus.PRACTICED: 2,
    LearningStatus.MASTERED: 3,
}


def compute_item_fields_hash(
    *,
    title: str,
    category: str,
    subcategory: str | None,
    knowledge_type: KnowledgeType | str,
    summary: str,
    detailed_explanation: str,
) -> str:
    """Compute canonical SHA-256 hash over a knowledge item's core semantic fields."""
    ktype = (
        knowledge_type.value
        if isinstance(knowledge_type, KnowledgeType)
        else str(knowledge_type)
    )
    payload = {
        "title_fp": compute_text_fingerprint(title),
        "category": category,
        "subcategory": (subcategory or "").strip().lower(),
        "knowledge_type": ktype,
        "summary": " ".join(summary.split()),
        "detailed_explanation": " ".join(detailed_explanation.split()),
    }
    return sha256_text(json.dumps(payload, sort_keys=True, ensure_ascii=False))


def compute_knowledge_content_hash(candidate: ExtractedKnowledgeCandidate) -> str:
    """Compute canonical SHA-256 hash for an extracted knowledge candidate."""
    return compute_item_fields_hash(
        title=candidate.title,
        category=candidate.category.value,
        subcategory=candidate.subcategory,
        knowledge_type=candidate.knowledge_type,
        summary=candidate.summary,
        detailed_explanation=candidate.detailed_explanation,
    )


def _union_ordered(*groups: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for item in group:
            cleaned = " ".join(item.strip().split())
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                merged.append(cleaned)
    return merged


def _normalize_for_containment(text: str) -> str:
    return " ".join(text.lower().split())


def _safe_merge_summary(
    existing: str, incoming: str, ai_merged: str | None
) -> str:
    if ai_merged and len(ai_merged) >= int(len(existing) * 0.8):
        return ai_merged
    if len(incoming) > len(existing):
        return incoming
    return existing


def _safe_merge_explanation(
    existing: str, incoming: str, ai_merged: str | None
) -> str:
    """Preserve existing depth: never replace a detailed note with a shorter summary."""
    if ai_merged and len(ai_merged) >= len(existing):
        return ai_merged

    existing_norm = _normalize_for_containment(existing)
    incoming_norm = _normalize_for_containment(incoming)
    if incoming_norm in existing_norm:
        return existing
    if existing_norm in incoming_norm:
        return incoming
    return f"{existing}\n\n{incoming}"


class ExistingKnowledgeSummary(BaseModel):
    """Lightweight immutable snapshot of a persisted KnowledgeItem for dedup/merging."""

    model_config = ConfigDict(frozen=True)

    id: str
    title: str
    category: str
    subcategory: str | None = None
    knowledge_type: KnowledgeType
    summary: str
    detailed_explanation: str
    key_takeaways: list[str] = Field(default_factory=list)
    practical_applications: list[str] = Field(default_factory=list)
    learning_status: LearningStatus
    confidence: float = Field(ge=0.0, le=1.0)
    content_hash: str


class CandidateMatch(BaseModel):
    """Ranked similarity match between an incoming candidate and an existing note."""

    model_config = ConfigDict(frozen=True)

    existing: ExistingKnowledgeSummary
    score: float = Field(ge=0.0, le=1.0)
    exact_title_match: bool = False


class MergedKnowledgeUpdate(BaseModel):
    """Validated enriched field values ready to apply to an existing KnowledgeItem."""

    model_config = ConfigDict(frozen=True)

    target_knowledge_id: str
    title: str
    category: str
    subcategory: str | None = None
    knowledge_type: KnowledgeType
    summary: str
    detailed_explanation: str
    key_takeaways: list[str] = Field(default_factory=list)
    practical_applications: list[str] = Field(default_factory=list)
    learning_status: LearningStatus
    confidence: float = Field(ge=0.0, le=1.0)
    content_hash: str
    schema_version: str
    prompt_version: str
    model_used: str
    content_changed: bool = True


class KnowledgeMergeService:
    """Safely enrich an existing knowledge note without degrading existing detail."""

    def merge(
        self,
        existing: ExistingKnowledgeSummary,
        incoming: ExtractedKnowledgeCandidate,
        *,
        ai_decision: MergeDecisionResponse | None = None,
        schema_version: str,
        prompt_version: str,
        model_used: str,
    ) -> MergedKnowledgeUpdate:
        """Produce a non-destructive update combining `existing` and `incoming`."""
        title = (
            ai_decision.merged_title
            if ai_decision is not None and ai_decision.merged_title
            else existing.title
        )
        existing_cat = normalize_category(existing.category)
        category = (
            existing_cat.value
            if existing_cat != KnowledgeCategory.OTHER
            else incoming.category.value
        )
        subcategory = existing.subcategory or incoming.subcategory
        summary = _safe_merge_summary(
            existing.summary,
            incoming.summary,
            ai_decision.merged_summary if ai_decision is not None else None,
        )
        detailed_explanation = _safe_merge_explanation(
            existing.detailed_explanation,
            incoming.detailed_explanation,
            ai_decision.merged_detailed_explanation if ai_decision is not None else None,
        )
        key_takeaways = _union_ordered(
            existing.key_takeaways,
            incoming.key_takeaways,
            ai_decision.additional_key_takeaways if ai_decision is not None else (),
        )
        practical_applications = _union_ordered(
            existing.practical_applications,
            incoming.practical_applications,
            ai_decision.additional_practical_applications if ai_decision is not None else (),
        )
        learning_status = (
            incoming.learning_status
            if _LEARNING_STATUS_RANK[incoming.learning_status]
            > _LEARNING_STATUS_RANK[existing.learning_status]
            else existing.learning_status
        )
        confidence = max(existing.confidence, incoming.confidence)
        new_hash = compute_item_fields_hash(
            title=title,
            category=category,
            subcategory=subcategory,
            knowledge_type=existing.knowledge_type,
            summary=summary,
            detailed_explanation=detailed_explanation,
        )
        content_changed = (
            new_hash != existing.content_hash
            or key_takeaways != existing.key_takeaways
            or practical_applications != existing.practical_applications
            or learning_status != existing.learning_status
            or confidence != existing.confidence
        )
        return MergedKnowledgeUpdate(
            target_knowledge_id=existing.id,
            title=title,
            category=category,
            subcategory=subcategory,
            knowledge_type=existing.knowledge_type,
            summary=summary,
            detailed_explanation=detailed_explanation,
            key_takeaways=key_takeaways,
            practical_applications=practical_applications,
            learning_status=learning_status,
            confidence=confidence,
            content_hash=new_hash,
            schema_version=schema_version,
            prompt_version=prompt_version,
            model_used=model_used,
            content_changed=content_changed,
        )
