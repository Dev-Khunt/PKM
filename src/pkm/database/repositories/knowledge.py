"""Repository for knowledge items, source provenance, and sync outbox jobs."""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pkm.config.logging import mask_secrets
from pkm.database.models.knowledge import KnowledgeItem, KnowledgeSource
from pkm.database.models.operations import SyncJob
from pkm.database.models.sources import Account, Conversation
from pkm.domain.enums import (
    KnowledgeType,
    LearningStatus,
    MessageRole,
    SyncOperation,
    SyncStatus,
)
from pkm.utils.dates import utc_now


@dataclass(frozen=True, slots=True)
class KnowledgeProvenance:
    """Aggregated source account and conversation metadata for a knowledge item."""

    account_keys: tuple[str, ...]
    conversations: tuple[str, ...]


class KnowledgeRepository:
    """Data access helpers for `knowledge_items`, `knowledge_sources`, and `sync_jobs`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, knowledge_id: str) -> KnowledgeItem | None:
        """Fetch a knowledge item by stable ID."""
        return self._session.get(KnowledgeItem, knowledge_id)

    def get_by_content_hash(self, content_hash: str) -> KnowledgeItem | None:
        """Fetch an active knowledge item matching an exact canonical content hash."""
        stmt = (
            select(KnowledgeItem)
            .where(
                KnowledgeItem.content_hash == content_hash,
                KnowledgeItem.is_archived.is_(False),
            )
            .limit(1)
        )
        return self._session.scalar(stmt)

    def list_active_items(self, *, limit: int = 1_000) -> list[KnowledgeItem]:
        """List active (non-archived) knowledge items ordered most recently updated first."""
        stmt = (
            select(KnowledgeItem)
            .where(KnowledgeItem.is_archived.is_(False))
            .order_by(KnowledgeItem.last_updated_at.desc())
            .limit(limit)
        )
        return list(self._session.scalars(stmt))

    def update_item(
        self,
        item: KnowledgeItem,
        *,
        title: str,
        category: str,
        subcategory: str | None,
        knowledge_type: KnowledgeType,
        summary: str,
        detailed_explanation: str,
        key_takeaways: list[str],
        practical_applications: list[str],
        learning_status: LearningStatus,
        confidence: float,
        content_hash: str,
        schema_version: str,
        prompt_version: str,
        model_used: str,
    ) -> KnowledgeItem:
        """Enrich an existing knowledge item in-place while preserving its stable ID."""
        item.title = title
        item.category = category
        item.subcategory = subcategory
        item.knowledge_type = knowledge_type.value
        item.summary = summary
        item.detailed_explanation = detailed_explanation
        item.key_takeaways = key_takeaways
        item.practical_applications = practical_applications
        item.learning_status = learning_status.value
        item.confidence = confidence
        item.content_hash = content_hash
        item.schema_version = schema_version
        item.prompt_version = prompt_version
        item.model_used = model_used
        item.last_updated_at = utc_now()
        self._session.flush()
        return item

    def create_item(
        self,
        *,
        title: str,
        category: str,
        subcategory: str | None,
        knowledge_type: KnowledgeType,
        summary: str,
        detailed_explanation: str,
        key_takeaways: list[str],
        practical_applications: list[str],
        learning_status: LearningStatus,
        confidence: float,
        content_hash: str,
        schema_version: str,
        prompt_version: str,
        model_used: str,
    ) -> KnowledgeItem:
        """Persist a new knowledge item and flush to obtain its generated ID."""
        item = KnowledgeItem(
            title=title,
            category=category,
            subcategory=subcategory,
            knowledge_type=knowledge_type.value,
            summary=summary,
            detailed_explanation=detailed_explanation,
            key_takeaways=key_takeaways,
            practical_applications=practical_applications,
            learning_status=learning_status.value,
            confidence=confidence,
            content_hash=content_hash,
            schema_version=schema_version,
            prompt_version=prompt_version,
            model_used=model_used,
        )
        self._session.add(item)
        self._session.flush()
        return item

    def link_source(
        self,
        *,
        knowledge_item_id: str,
        conversation_id: str,
        source_role: MessageRole,
        message_id: str | None = None,
        evidence_excerpt: str | None = None,
    ) -> KnowledgeSource:
        """Idempotently link a knowledge item to a source conversation/message."""
        stmt = select(KnowledgeSource).where(
            KnowledgeSource.knowledge_item_id == knowledge_item_id,
            KnowledgeSource.conversation_id == conversation_id,
        )
        if message_id is None:
            stmt = stmt.where(KnowledgeSource.message_id.is_(None))
        else:
            stmt = stmt.where(KnowledgeSource.message_id == message_id)

        existing = self._session.scalar(stmt)
        if existing is not None:
            return existing

        link = KnowledgeSource(
            knowledge_item_id=knowledge_item_id,
            conversation_id=conversation_id,
            message_id=message_id,
            source_role=source_role.value,
            evidence_excerpt=evidence_excerpt,
        )
        self._session.add(link)
        self._session.flush()
        return link

    def enqueue_sync_job(
        self,
        *,
        entity_id: str,
        operation: SyncOperation = SyncOperation.UPSERT,
        target: str = "google_sheets",
        entity_type: str = "knowledge_item",
    ) -> SyncJob:
        """Idempotently enqueue a pending outbox sync job in the active transaction."""
        existing_stmt = (
            select(SyncJob)
            .where(
                SyncJob.target == target,
                SyncJob.entity_type == entity_type,
                SyncJob.entity_id == entity_id,
                SyncJob.operation == operation.value,
                SyncJob.status == SyncStatus.PENDING.value,
            )
            .limit(1)
        )
        existing = self._session.scalar(existing_stmt)
        if existing is not None:
            return existing

        job = SyncJob(
            target=target,
            entity_type=entity_type,
            entity_id=entity_id,
            operation=operation.value,
            status=SyncStatus.PENDING.value,
        )
        self._session.add(job)
        self._session.flush()
        return job

    def list_pending_sync_jobs(
        self, *, target: str = "google_sheets", limit: int = 100
    ) -> list[SyncJob]:
        """Return pending outbox jobs ordered oldest-first."""
        return self.list_retryable_sync_jobs(
            target=target, include_failed=False, limit=limit
        )

    def list_retryable_sync_jobs(
        self,
        *,
        target: str = "google_sheets",
        include_failed: bool = False,
        limit: int = 100,
    ) -> list[SyncJob]:
        """Return pending (and optionally failed) outbox jobs ordered oldest-first."""
        statuses = [SyncStatus.PENDING.value]
        if include_failed:
            statuses.append(SyncStatus.FAILED.value)
        stmt = (
            select(SyncJob)
            .where(SyncJob.target == target, SyncJob.status.in_(statuses))
            .order_by(SyncJob.created_at.asc(), SyncJob.id.asc())
            .limit(limit)
        )
        return list(self._session.scalars(stmt))

    def get_sync_jobs_by_ids(self, job_ids: list[str]) -> dict[str, SyncJob]:
        """Batch-load sync jobs by primary key."""
        if not job_ids:
            return {}
        stmt = select(SyncJob).where(SyncJob.id.in_(job_ids))
        return {job.id: job for job in self._session.scalars(stmt)}

    def mark_sync_job_succeeded(self, job: SyncJob) -> SyncJob:
        """Mark an outbox sync job as succeeded after remote confirmation."""
        now = utc_now()
        job.status = SyncStatus.SUCCEEDED.value
        job.attempt_count += 1
        job.last_error = None
        job.last_attempt_at = now
        job.updated_at = now
        self._session.flush()
        return job

    def mark_sync_job_failed(self, job: SyncJob, *, error: str) -> SyncJob:
        """Mark an outbox sync job as failed with a secret-scrubbed bounded error."""
        now = utc_now()
        job.status = SyncStatus.FAILED.value
        job.attempt_count += 1
        job.last_error = mask_secrets(error)[:2_000]
        job.last_attempt_at = now
        job.updated_at = now
        self._session.flush()
        return job

    def get_items_by_ids(self, item_ids: list[str]) -> dict[str, KnowledgeItem]:
        """Batch-load knowledge items by stable ID in a single query."""
        if not item_ids:
            return {}
        stmt = select(KnowledgeItem).where(KnowledgeItem.id.in_(item_ids))
        return {item.id: item for item in self._session.scalars(stmt)}

    def get_provenance_map(self, item_ids: list[str]) -> dict[str, KnowledgeProvenance]:
        """Batch-load unique source accounts and conversations for knowledge items."""
        if not item_ids:
            return {}
        stmt = (
            select(
                KnowledgeSource.knowledge_item_id,
                Account.account_key,
                Conversation.title,
                Conversation.source_conversation_id,
                Conversation.id,
            )
            .join(Conversation, KnowledgeSource.conversation_id == Conversation.id)
            .join(Account, Conversation.account_id == Account.id)
            .where(KnowledgeSource.knowledge_item_id.in_(item_ids))
        )
        accounts_by_item: dict[str, set[str]] = {}
        convs_by_item: dict[str, set[str]] = {}
        for item_id, account_key, title, source_conv_id, conv_id in self._session.execute(stmt):
            key = str(item_id)
            accounts_by_item.setdefault(key, set()).add(str(account_key))
            conv_label = (
                str(title).strip()
                or (str(source_conv_id).strip() if source_conv_id else "")
                or str(conv_id)
            )
            convs_by_item.setdefault(key, set()).add(conv_label)

        return {
            item_id: KnowledgeProvenance(
                account_keys=tuple(sorted(accounts_by_item.get(item_id, set()))),
                conversations=tuple(sorted(convs_by_item.get(item_id, set()))),
            )
            for item_id in item_ids
        }

    def count_active_items(self) -> int:
        """Return total number of active (non-archived) knowledge items."""
        stmt = select(func.count()).select_from(KnowledgeItem).where(
            KnowledgeItem.is_archived.is_(False)
        )
        return int(self._session.scalar(stmt) or 0)

    def count_sync_jobs_by_status(self, *, target: str = "google_sheets") -> dict[str, int]:
        """Return counts of outbox sync jobs grouped by status for a target."""
        stmt = (
            select(SyncJob.status, func.count())
            .where(SyncJob.target == target)
            .group_by(SyncJob.status)
        )
        return {str(status): int(count) for status, count in self._session.execute(stmt)}

