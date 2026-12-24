"""End-to-end conversation processing pipeline from pending jobs to persisted knowledge."""

import logging

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from pkm.ai.service import AIService
from pkm.config.logging import mask_secrets
from pkm.database.models.operations import SystemEvent
from pkm.database.repositories.accounts import AccountRepository
from pkm.database.repositories.conversations import ConversationRepository
from pkm.database.repositories.operations import JobRepository
from pkm.domain.enums import (
    JobStatus,
    JobType,
    MessageRole,
    ProcessingStatus,
)
from pkm.domain.exceptions import AIDailyBudgetExceededError, AIProviderError
from pkm.knowledge.service import KnowledgeService
from pkm.normalization.content_normalizer import RawMessageInput, normalize_conversation
from pkm.normalization.redactor import SecretRedactor
from pkm.processing.deduplication import KnowledgeDeduplicator
from pkm.processing.eligibility import EligibilityFilter
from pkm.processing.extraction import (
    EXTRACTION_CHUNK_CHECKPOINT_SCOPE,
    KnowledgeExtractor,
)

logger = logging.getLogger(__name__)


class ConversationProcessResult(BaseModel):
    """Outcome of processing a single queued conversation job."""

    model_config = ConfigDict(frozen=True)

    conversation_id: str
    job_id: str | None = None
    status: ProcessingStatus
    items_created: int = Field(default=0, ge=0)
    items_enriched: int = Field(default=0, ge=0)
    items_skipped_duplicate: int = Field(default=0, ge=0)
    used_fallback: bool = False
    model_used: str | None = None
    chunks_processed: int = Field(default=0, ge=0)
    chunks_resumed: int = Field(default=0, ge=0)
    error_message: str | None = None


class ProcessingRunSummary(BaseModel):
    """Aggregate metrics across all jobs handled in a processing pass."""

    model_config = ConfigDict(frozen=True)

    results: list[ConversationProcessResult] = Field(default_factory=list)

    @property
    def processed_count(self) -> int:
        return sum(1 for r in self.results if r.status == ProcessingStatus.PROCESSED)

    @property
    def skipped_count(self) -> int:
        return sum(
            1
            for r in self.results
            if r.status in (ProcessingStatus.SKIPPED_LOW_VALUE, ProcessingStatus.SKIPPED_EXCLUDED)
        )

    @property
    def deferred_count(self) -> int:
        return sum(1 for r in self.results if r.status == ProcessingStatus.DEFERRED_BUDGET)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.results if r.status == ProcessingStatus.FAILED)

    @property
    def items_created(self) -> int:
        return sum(r.items_created for r in self.results)

    @property
    def items_enriched(self) -> int:
        return sum(r.items_enriched for r in self.results)

    @property
    def has_failures(self) -> bool:
        return self.failed_count > 0


class ProcessingPipeline:
    """Coordinate normalization, eligibility, redaction, AI extraction, and SQLite persistence."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        ai_service: AIService,
        eligibility_filter: EligibilityFilter | None = None,
        redactor: SecretRedactor | None = None,
        extractor: KnowledgeExtractor | None = None,
        knowledge_service: KnowledgeService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._ai_service = ai_service
        self._eligibility = eligibility_filter or EligibilityFilter()
        self._redactor = redactor or SecretRedactor()
        self._extractor = extractor or KnowledgeExtractor(
            ai_service=ai_service,
            session_factory=session_factory,
        )
        self._knowledge_service = knowledge_service or KnowledgeService(
            session_factory=session_factory,
            ai_service=ai_service,
            deduplicator=KnowledgeDeduplicator(),
        )

    def _select_job_ids(self, *, limit: int, conversation_id: str | None) -> list[str]:
        with self._session_factory() as session, session.begin():
            job_repo = JobRepository(session)
            if conversation_id is not None:
                existing = job_repo.list_pending_for_conversation(conversation_id)
                if existing:
                    return [job.id for job in existing[:limit]]
                conv = ConversationRepository(session).get_by_id(conversation_id)
                if conv is None:
                    raise ValueError(f"Conversation not found: {conversation_id!r}")
                created = job_repo.create(
                    job_type=JobType.EXTRACT_KNOWLEDGE,
                    account_id=conv.account_id,
                    conversation_id=conv.id,
                )
                return [created.id]

            pending = job_repo.list_by_status(JobStatus.PENDING, limit=limit)
            return [job.id for job in pending]

    def process_pending_jobs(
        self,
        *,
        limit: int = 50,
        conversation_id: str | None = None,
        job_ids: list[str] | None = None,
    ) -> ProcessingRunSummary:
        """Process queued extraction jobs with per-conversation failure isolation."""
        selected_job_ids = (
            list(job_ids)
            if job_ids is not None
            else self._select_job_ids(limit=limit, conversation_id=conversation_id)
        )
        results: list[ConversationProcessResult] = []
        completed_conversations: set[str] = set()
        failed_conversations: dict[str, tuple[JobStatus, str]] = {}

        for job_id in selected_job_ids:
            outcome = self._process_single_job(
                job_id=job_id,
                completed_conversations=completed_conversations,
                failed_conversations=failed_conversations,
            )
            if outcome is not None:
                results.append(outcome)

        return ProcessingRunSummary(results=results)

    def _process_single_job(
        self,
        *,
        job_id: str,
        completed_conversations: set[str],
        failed_conversations: dict[str, tuple[JobStatus, str]],
    ) -> ConversationProcessResult | None:
        with self._session_factory() as session, session.begin():
            job_repo = JobRepository(session)
            job = job_repo.get_by_id(job_id)
            if job is None or job.conversation_id is None:
                if job is not None:
                    job_repo.mark_failed(job, error="Job is missing conversation_id.")
                return None

            conv_id = job.conversation_id
            if (
                job.job_type == JobType.EXTRACT_KNOWLEDGE.value
                and conv_id in completed_conversations
            ):
                job_repo.mark_succeeded(job)
                return None

            if (
                job.job_type == JobType.EXTRACT_KNOWLEDGE.value
                and conv_id in failed_conversations
            ):
                prev_status, prev_reason = failed_conversations[conv_id]
                if prev_status == JobStatus.DEFERRED:
                    job_repo.mark_deferred(job, reason=prev_reason)
                else:
                    job_repo.mark_failed(job, error=prev_reason)
                return None

            conv_repo = ConversationRepository(session)
            conv_row = conv_repo.get_by_id(conv_id)
            if conv_row is None:
                job_repo.mark_failed(job, error=f"Conversation {conv_id} not found.")
                return None

            job_repo.mark_running(job)
            account_row = AccountRepository(session).get_by_id(conv_row.account_id)
            account_key = account_row.account_key if account_row is not None else None
            db_messages = conv_repo.list_messages(conversation_id=conv_row.id)

            raw_title = conv_row.title
            source_conv_id = conv_row.source_conversation_id
            source_url = conv_row.source_url
            raw_inputs = [
                RawMessageInput(
                    role=MessageRole(msg.role),
                    content=msg.content,
                    sequence_number=msg.sequence_number,
                    source_message_id=msg.source_message_id,
                    message_id=msg.id,
                    source_timestamp=msg.source_timestamp,
                )
                for msg in db_messages
            ]
            msg_ref_lookup: dict[str, tuple[str, MessageRole]] = {}
            for msg in db_messages:
                role = MessageRole(msg.role)
                msg_ref_lookup[msg.id] = (msg.id, role)
                msg_ref_lookup[f"seq:{msg.sequence_number}"] = (msg.id, role)
                if msg.source_message_id:
                    msg_ref_lookup[msg.source_message_id] = (msg.id, role)

        normalized = normalize_conversation(
            title=raw_title,
            messages=raw_inputs,
            conversation_id=conv_id,
            source_conversation_id=source_conv_id,
            account_key=account_key,
            source_url=source_url,
        )

        decision = self._eligibility.evaluate(normalized)
        if not decision.is_eligible:
            with self._session_factory() as session, session.begin():
                ConversationRepository(session).update_processing_status(
                    conv_id, decision.status
                )
                job_row = JobRepository(session).get_by_id(job_id)
                if job_row is not None:
                    JobRepository(session).mark_succeeded(job_row)
            completed_conversations.add(conv_id)
            logger.info(
                "Skipped conversation %s (%s): %s",
                conv_id,
                decision.status.value,
                decision.reason,
            )
            return ConversationProcessResult(
                conversation_id=conv_id,
                job_id=job_id,
                status=decision.status,
            )

        redacted, redaction_counts = self._redactor.redact_conversation(normalized)
        if redaction_counts:
            logger.info(
                "Redacted %d sensitive match(es) before AI extraction for conversation %s",
                sum(redaction_counts.values()),
                conv_id,
            )

        checkpoint_key = KnowledgeExtractor.checkpoint_key(redacted)
        try:
            extraction = self._extractor.extract(redacted, job_id=job_id)
            final_status, persist_outcome = (
                self._knowledge_service.persist_conversation_knowledge(
                    conv_id=conv_id,
                    job_id=job_id,
                    candidates=extraction.items,
                    contains_durable_knowledge=extraction.contains_durable_knowledge,
                    schema_version=extraction.schema_version,
                    prompt_version=extraction.prompt_version,
                    model_used=extraction.model_used,
                    msg_ref_lookup=msg_ref_lookup,
                    checkpoint_scope=EXTRACTION_CHUNK_CHECKPOINT_SCOPE,
                    checkpoint_key=checkpoint_key,
                )
            )
        except AIDailyBudgetExceededError as exc:
            safe_error = mask_secrets(str(exc))
            logger.warning(
                "Deferring job %s for %s due to AI budget: %s", job_id, conv_id, safe_error
            )
            with self._session_factory() as session, session.begin():
                ConversationRepository(session).update_processing_status(
                    conv_id, ProcessingStatus.DEFERRED_BUDGET
                )
                job_row = JobRepository(session).get_by_id(job_id)
                if job_row is not None:
                    JobRepository(session).mark_deferred(job_row, reason=safe_error)
            failed_conversations[conv_id] = (JobStatus.DEFERRED, safe_error)
            return ConversationProcessResult(
                conversation_id=conv_id,
                job_id=job_id,
                status=ProcessingStatus.DEFERRED_BUDGET,
                error_message=safe_error,
            )
        except (AIProviderError, Exception) as exc:
            safe_error = mask_secrets(str(exc))
            logger.exception("Extraction failed for job %s (conversation %s)", job_id, conv_id)
            with self._session_factory() as session, session.begin():
                ConversationRepository(session).update_processing_status(
                    conv_id, ProcessingStatus.FAILED
                )
                job_row = JobRepository(session).get_by_id(job_id)
                if job_row is not None:
                    JobRepository(session).mark_failed(job_row, error=safe_error)
                session.add(
                    SystemEvent(
                        level="ERROR",
                        event_type="extraction_failed",
                        message=f"Extraction failed for conversation {conv_id}: {safe_error}",
                        metadata_json={"conversation_id": conv_id, "job_id": job_id},
                    )
                )
            failed_conversations[conv_id] = (JobStatus.FAILED, safe_error)
            return ConversationProcessResult(
                conversation_id=conv_id,
                job_id=job_id,
                status=ProcessingStatus.FAILED,
                error_message=safe_error,
            )

        completed_conversations.add(conv_id)
        return ConversationProcessResult(
            conversation_id=conv_id,
            job_id=job_id,
            status=final_status,
            items_created=persist_outcome.items_created,
            items_enriched=persist_outcome.items_enriched,
            items_skipped_duplicate=persist_outcome.items_skipped_duplicate,
            used_fallback=extraction.used_fallback or persist_outcome.used_fallback,
            model_used=extraction.model_used or None,
            chunks_processed=extraction.chunks_processed,
            chunks_resumed=extraction.chunks_resumed,
        )
