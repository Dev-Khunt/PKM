"""Knowledge persistence service coordinating deduplication, AI merging, and SQLite commits."""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from pkm.ai.prompts.extraction import ExtractedKnowledgeCandidate
from pkm.ai.prompts.merge import (
    MergeAction,
    MergeDecisionResponse,
    build_merge_system_prompt,
    build_merge_user_prompt,
)
from pkm.ai.service import AIService
from pkm.database.models.knowledge import KnowledgeItem
from pkm.database.repositories.conversations import ConversationRepository
from pkm.database.repositories.knowledge import KnowledgeRepository
from pkm.database.repositories.operations import CheckpointRepository, JobRepository
from pkm.domain.enums import (
    KnowledgeType,
    LearningStatus,
    MessageRole,
    ProcessingStatus,
    SyncOperation,
)
from pkm.knowledge.merge_service import (
    CandidateMatch,
    ExistingKnowledgeSummary,
    KnowledgeMergeService,
    MergedKnowledgeUpdate,
    compute_knowledge_content_hash,
)

logger = logging.getLogger(__name__)


class CandidateFinder(Protocol):
    """Structural protocol implemented by `KnowledgeDeduplicator`."""

    def find_exact_hash_match(
        self,
        candidate_hash: str,
        existing_items: Sequence[ExistingKnowledgeSummary],
    ) -> ExistingKnowledgeSummary | None: ...

    def find_candidates(
        self,
        candidate: ExtractedKnowledgeCandidate,
        existing_items: Sequence[ExistingKnowledgeSummary],
    ) -> list[CandidateMatch]: ...


class KnowledgePersistOutcome(BaseModel):
    """Aggregate persistence counts produced while committing extracted items."""

    model_config = ConfigDict(frozen=True)

    items_created: int = Field(default=0, ge=0)
    items_enriched: int = Field(default=0, ge=0)
    items_skipped_duplicate: int = Field(default=0, ge=0)
    merge_ai_calls: int = Field(default=0, ge=0)
    used_fallback: bool = False


@dataclass(frozen=True, slots=True)
class _PlannedWrite:
    action: MergeAction
    candidate: ExtractedKnowledgeCandidate
    item_hash: str
    target_id: str | None = None
    merged_update: MergedKnowledgeUpdate | None = None


def _to_summary(item: KnowledgeItem) -> ExistingKnowledgeSummary:
    return ExistingKnowledgeSummary(
        id=item.id,
        title=item.title,
        category=item.category,
        subcategory=item.subcategory,
        knowledge_type=KnowledgeType(item.knowledge_type),
        summary=item.summary,
        detailed_explanation=item.detailed_explanation,
        key_takeaways=list(item.key_takeaways or []),
        practical_applications=list(item.practical_applications or []),
        learning_status=LearningStatus(item.learning_status),
        confidence=float(item.confidence),
        content_hash=item.content_hash,
    )


def _resolve_source_messages(
    refs: Sequence[str],
    msg_ref_lookup: Mapping[str, tuple[str, MessageRole]],
) -> list[tuple[str, MessageRole]]:
    resolved: list[tuple[str, MessageRole]] = []
    seen: set[str] = set()
    for ref in refs:
        matched = msg_ref_lookup.get(ref)
        if matched is not None and matched[0] not in seen:
            seen.add(matched[0])
            resolved.append(matched)
    return resolved


class KnowledgeService:
    """Persist extracted knowledge items with deduplication, safe merging, and outbox sync."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        ai_service: AIService,
        deduplicator: CandidateFinder,
        merge_service: KnowledgeMergeService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._ai_service = ai_service
        self._deduplicator = deduplicator
        self._merge_service = merge_service or KnowledgeMergeService()
        self._merge_system_prompt = build_merge_system_prompt()

    def _load_active_summaries(self) -> list[ExistingKnowledgeSummary]:
        with self._session_factory() as session:
            rows = KnowledgeRepository(session).list_active_items()
            return [_to_summary(row) for row in rows]

    def _decide_action(
        self,
        *,
        candidate: ExtractedKnowledgeCandidate,
        matches: list[CandidateMatch],
        job_id: str | None,
    ) -> tuple[MergeDecisionResponse, bool, str]:
        user_prompt = build_merge_user_prompt(candidate, matches)
        ai_result = self._ai_service.generate_structured(
            operation="merge_decision",
            system_prompt=self._merge_system_prompt,
            user_prompt=user_prompt,
            schema_model=MergeDecisionResponse,
            temperature=0.0,
            max_output_tokens=1_536,
            job_id=job_id,
        )
        return ai_result.data, ai_result.meta.used_fallback, ai_result.meta.model

    def _plan_writes(
        self,
        *,
        candidates: Sequence[ExtractedKnowledgeCandidate],
        schema_version: str,
        prompt_version: str,
        default_model_used: str,
        job_id: str | None,
    ) -> tuple[list[_PlannedWrite], int, bool]:
        if not candidates:
            return [], 0, False

        existing_list = self._load_active_summaries()
        existing_by_id = {item.id: item for item in existing_list}

        plans: list[_PlannedWrite] = []
        merge_ai_calls = 0
        used_fallback = False

        for candidate in candidates:
            item_hash = compute_knowledge_content_hash(candidate)

            # Tier 1: Exact content-hash duplicate (0 AI tokens).
            exact = self._deduplicator.find_exact_hash_match(item_hash, existing_list)
            if exact is not None:
                plans.append(
                    _PlannedWrite(
                        action=MergeAction.SKIP_DUPLICATE,
                        candidate=candidate,
                        item_hash=item_hash,
                        target_id=exact.id,
                    )
                )
                continue

            # Tier 2: Fast local candidate retrieval (0 AI tokens).
            matches = self._deduplicator.find_candidates(candidate, existing_list)
            if not matches:
                plans.append(
                    _PlannedWrite(
                        action=MergeAction.CREATE_NEW,
                        candidate=candidate,
                        item_hash=item_hash,
                    )
                )
                continue

            # Tier 3: AI merge decision for ambiguous/similar matches only.
            decision, fb_used, merge_model = self._decide_action(
                candidate=candidate,
                matches=matches,
                job_id=job_id,
            )
            merge_ai_calls += 1
            used_fallback = used_fallback or fb_used

            valid_match_ids = {m.existing.id for m in matches}
            target_id = decision.target_knowledge_id
            if target_id not in valid_match_ids:
                if decision.action != MergeAction.CREATE_NEW and matches[0].exact_title_match:
                    target_id = matches[0].existing.id
                else:
                    target_id = None

            if decision.action == MergeAction.SKIP_DUPLICATE and target_id is not None:
                plans.append(
                    _PlannedWrite(
                        action=MergeAction.SKIP_DUPLICATE,
                        candidate=candidate,
                        item_hash=item_hash,
                        target_id=target_id,
                    )
                )
                continue

            if decision.action == MergeAction.ENRICH_EXISTING and target_id is not None:
                target_summary = existing_by_id[target_id]
                effective_model = default_model_used or merge_model
                merged = self._merge_service.merge(
                    target_summary,
                    candidate,
                    ai_decision=decision,
                    schema_version=schema_version,
                    prompt_version=prompt_version,
                    model_used=effective_model,
                )
                # Update in-memory snapshot so later items in the same batch see the enrichment.
                updated_summary = ExistingKnowledgeSummary(
                    id=target_summary.id,
                    title=merged.title,
                    category=merged.category,
                    subcategory=merged.subcategory,
                    knowledge_type=merged.knowledge_type,
                    summary=merged.summary,
                    detailed_explanation=merged.detailed_explanation,
                    key_takeaways=merged.key_takeaways,
                    practical_applications=merged.practical_applications,
                    learning_status=merged.learning_status,
                    confidence=merged.confidence,
                    content_hash=merged.content_hash,
                )
                existing_by_id[target_id] = updated_summary
                existing_list = [
                    updated_summary if item.id == target_id else item for item in existing_list
                ]
                plans.append(
                    _PlannedWrite(
                        action=MergeAction.ENRICH_EXISTING,
                        candidate=candidate,
                        item_hash=merged.content_hash,
                        target_id=target_id,
                        merged_update=merged,
                    )
                )
                continue

            plans.append(
                _PlannedWrite(
                    action=MergeAction.CREATE_NEW,
                    candidate=candidate,
                    item_hash=item_hash,
                )
            )

        return plans, merge_ai_calls, used_fallback

    def persist_conversation_knowledge(
        self,
        *,
        conv_id: str,
        job_id: str | None,
        candidates: Sequence[ExtractedKnowledgeCandidate],
        contains_durable_knowledge: bool,
        schema_version: str,
        prompt_version: str,
        model_used: str,
        msg_ref_lookup: Mapping[str, tuple[str, MessageRole]],
        checkpoint_scope: str | None = None,
        checkpoint_key: str | None = None,
    ) -> tuple[ProcessingStatus, KnowledgePersistOutcome]:
        """Deduplicate, merge, and atomically commit knowledge items, sources, and sync jobs."""
        if not contains_durable_knowledge and not candidates:
            final_status = ProcessingStatus.SKIPPED_LOW_VALUE
            plans: list[_PlannedWrite] = []
            merge_ai_calls = 0
            used_fallback = False
        else:
            final_status = ProcessingStatus.PROCESSED
            plans, merge_ai_calls, used_fallback = self._plan_writes(
                candidates=candidates,
                schema_version=schema_version,
                prompt_version=prompt_version,
                default_model_used=model_used,
                job_id=job_id,
            )

        items_created = 0
        items_enriched = 0
        items_skipped_dup = 0

        with self._session_factory() as session, session.begin():
            conv_repo = ConversationRepository(session)
            job_repo = JobRepository(session)
            knowledge_repo = KnowledgeRepository(session)

            for plan in plans:
                cand = plan.candidate
                evidence_excerpt = "\n".join(cand.evidence)[:1_000] if cand.evidence else None

                if plan.action == MergeAction.SKIP_DUPLICATE and plan.target_id is not None:
                    target_item_id = plan.target_id
                    items_skipped_dup += 1
                elif (
                    plan.action == MergeAction.ENRICH_EXISTING
                    and plan.target_id is not None
                    and plan.merged_update is not None
                ):
                    target_row = knowledge_repo.get_by_id(plan.target_id)
                    if target_row is None:
                        continue
                    upd = plan.merged_update
                    if upd.content_changed:
                        knowledge_repo.update_item(
                            target_row,
                            title=upd.title,
                            category=upd.category,
                            subcategory=upd.subcategory,
                            knowledge_type=upd.knowledge_type,
                            summary=upd.summary,
                            detailed_explanation=upd.detailed_explanation,
                            key_takeaways=upd.key_takeaways,
                            practical_applications=upd.practical_applications,
                            learning_status=upd.learning_status,
                            confidence=upd.confidence,
                            content_hash=upd.content_hash,
                            schema_version=upd.schema_version,
                            prompt_version=upd.prompt_version,
                            model_used=upd.model_used,
                        )
                        knowledge_repo.enqueue_sync_job(
                            entity_id=target_row.id,
                            operation=SyncOperation.UPSERT,
                        )
                        items_enriched += 1
                    else:
                        items_skipped_dup += 1
                    target_item_id = target_row.id
                else:
                    # Final exact-hash check inside transaction for safety under re-runs.
                    existing_exact = knowledge_repo.get_by_content_hash(plan.item_hash)
                    if existing_exact is not None:
                        target_item_id = existing_exact.id
                        items_skipped_dup += 1
                    else:
                        created = knowledge_repo.create_item(
                            title=cand.title,
                            category=cand.category.value,
                            subcategory=cand.subcategory,
                            knowledge_type=cand.knowledge_type,
                            summary=cand.summary,
                            detailed_explanation=cand.detailed_explanation,
                            key_takeaways=cand.key_takeaways,
                            practical_applications=cand.practical_applications,
                            learning_status=cand.learning_status,
                            confidence=cand.confidence,
                            content_hash=plan.item_hash,
                            schema_version=schema_version,
                            prompt_version=prompt_version,
                            model_used=model_used,
                        )
                        target_item_id = created.id
                        items_created += 1
                        knowledge_repo.enqueue_sync_job(
                            entity_id=target_item_id,
                            operation=SyncOperation.UPSERT,
                        )

                resolved_msgs = _resolve_source_messages(cand.source_message_ids, msg_ref_lookup)
                if resolved_msgs:
                    for db_msg_id, role in resolved_msgs:
                        knowledge_repo.link_source(
                            knowledge_item_id=target_item_id,
                            conversation_id=conv_id,
                            message_id=db_msg_id,
                            source_role=role,
                            evidence_excerpt=evidence_excerpt,
                        )
                else:
                    knowledge_repo.link_source(
                        knowledge_item_id=target_item_id,
                        conversation_id=conv_id,
                        message_id=None,
                        source_role=MessageRole.ASSISTANT,
                        evidence_excerpt=evidence_excerpt,
                    )

            conv_repo.update_processing_status(conv_id, final_status)
            if job_id is not None:
                job_row = job_repo.get_by_id(job_id)
                if job_row is not None:
                    job_repo.mark_succeeded(job_row)
            if checkpoint_scope is not None and checkpoint_key is not None:
                CheckpointRepository(session).delete(
                    scope=checkpoint_scope,
                    scope_key=checkpoint_key,
                )

        return final_status, KnowledgePersistOutcome(
            items_created=items_created,
            items_enriched=items_enriched,
            items_skipped_duplicate=items_skipped_dup,
            merge_ai_calls=merge_ai_calls,
            used_fallback=used_fallback,
        )
