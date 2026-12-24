"""Orchestration service for multi-account conversation collection and persistence."""

import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session, sessionmaker

from pkm.collectors.base import (
    AccountCollectionResult,
    CollectedConversation,
    CollectedMessage,
    Collector,
    StoredConversationAnchor,
    StoredMessageAnchor,
    build_raw_payload,
    compute_conversation_hash,
)
from pkm.config.settings import AccountConfig
from pkm.database.models.operations import SystemEvent
from pkm.database.models.sources import Conversation
from pkm.database.repositories import (
    AccountRepository,
    CheckpointRepository,
    ConversationRepository,
    JobRepository,
    MessageInput,
)
from pkm.domain.enums import CollectionStatus, JobType, MessageRole, Platform
from pkm.utils.dates import utc_now

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class AccountPersistStats:
    """Per-account collection and persistence summary."""

    account_key: str
    status: CollectionStatus
    fetched_count: int = 0
    new_or_changed_count: int = 0
    unchanged_count: int = 0
    incremental_count: int = 0
    error_message: str | None = None
    diagnostic_path: str | None = None


@dataclass(slots=True)
class CollectionRunSummary:
    """Aggregate summary across all enabled accounts in a collection run."""

    accounts: list[AccountPersistStats] = field(default_factory=list)

    @property
    def has_failures(self) -> bool:
        """Return True if any account did not reach full COLLECTED status."""
        return any(item.status != CollectionStatus.COLLECTED for item in self.accounts)


class CollectionService:
    """Coordinate collectors and persist collected conversations idempotently."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        collectors: dict[Platform, Collector],
    ) -> None:
        self._session_factory = session_factory
        self._collectors = collectors

    def collect_accounts(
        self,
        accounts: list[AccountConfig],
        *,
        top_n: int,
        full_refresh: bool = False,
    ) -> CollectionRunSummary:
        """Collect recent chats for each enabled account with failure isolation."""
        summary = CollectionRunSummary()

        for account in accounts:
            if not account.enabled:
                logger.info("Skipping disabled account %s", account.account_key)
                continue

            stats = self._collect_single_account(
                account, top_n=top_n, full_refresh=full_refresh
            )
            summary.accounts.append(stats)

        return summary

    def _load_known_anchors(self, account_key: str) -> dict[str, StoredConversationAnchor]:
        """Load persisted tail anchors for an account to enable bottom-up stopping."""
        with self._session_factory() as session:
            account_row = AccountRepository(session).get_by_key(account_key)
            if account_row is None:
                return {}
            anchor_rows = ConversationRepository(session).get_conversation_anchors(
                account_id=account_row.id, tail_size=2
            )
            return {
                source_id: StoredConversationAnchor(
                    source_conversation_id=row.source_conversation_id,
                    title=row.title,
                    content_hash=row.content_hash,
                    message_count=row.message_count,
                    tail_messages=[
                        StoredMessageAnchor(
                            sequence_number=msg.sequence_number,
                            role=msg.role,
                            content_hash=msg.content_hash,
                            source_message_id=msg.source_message_id,
                        )
                        for msg in row.tail_messages
                    ],
                )
                for source_id, row in anchor_rows.items()
            }

    def _collect_single_account(
        self,
        account: AccountConfig,
        *,
        top_n: int,
        full_refresh: bool = False,
    ) -> AccountPersistStats:
        collector = self._collectors.get(account.platform)
        if collector is None:
            msg = f"No collector registered for platform {account.platform.value!r}"
            logger.error(msg)
            return AccountPersistStats(
                account_key=account.account_key,
                status=CollectionStatus.FAILED,
                error_message=msg,
            )

        known_conversations = (
            None if full_refresh else self._load_known_anchors(account.account_key)
        )
        try:
            result = collector.collect_recent(
                account,
                top_n=top_n,
                known_conversations=known_conversations,
            )
        except Exception as exc:
            logger.exception("Collector crashed for account %s", account.account_key)
            result = AccountCollectionResult(
                account_key=account.account_key,
                status=CollectionStatus.FAILED,
                error_message=str(exc),
            )

        return self._persist_account_result(account, result)

    def _persist_incremental_conversation(
        self,
        *,
        conv_repo: ConversationRepository,
        job_repo: JobRepository,
        account_id: str,
        existing: Conversation,
        conv: CollectedConversation,
        status: CollectionStatus,
    ) -> bool:
        """Persist an incremental update, preserving unchanged prefix message IDs.

        Returns True when conversation content changed, False when unchanged.
        """
        if (
            not conv.messages
            and conv.title == existing.title
            and conv.content_hash == existing.content_hash
        ):
            conv_repo.touch_unchanged_conversation(
                existing,
                collection_status=status,
                source_url=conv.source_url,
            )
            return False

        existing_msgs = conv_repo.list_messages(conversation_id=existing.id)
        prefix_count = (
            min(conv.matched_prefix_count, len(existing_msgs))
            if conv.matched_prefix_count is not None
            else len(existing_msgs)
        )
        kept_collected: list[CollectedMessage] = [
            CollectedMessage(
                role=MessageRole(msg.role),
                content=msg.content,
                sequence_number=idx,
                source_message_id=msg.source_message_id,
                source_timestamp=msg.source_timestamp,
                content_hash=msg.content_hash,
            )
            for idx, msg in enumerate(existing_msgs[:prefix_count])
        ]
        kept_source_ids = {
            msg.source_message_id for msg in kept_collected if msg.source_message_id is not None
        }

        reindexed_tail: list[CollectedMessage] = []
        next_seq = len(kept_collected)
        for msg in conv.messages:
            if msg.source_message_id is not None and msg.source_message_id in kept_source_ids:
                continue
            if msg.source_message_id is not None:
                kept_source_ids.add(msg.source_message_id)
            reindexed_tail.append(msg.model_copy(update={"sequence_number": next_seq}))
            next_seq += 1

        merged_messages = kept_collected + reindexed_tail
        merged_hash = compute_conversation_hash(conv.title, merged_messages)
        merged_raw_payload = build_raw_payload(
            source_conversation_id=conv.source_conversation_id,
            source_url=conv.source_url,
            title=conv.title,
            messages=merged_messages,
        )
        conv_row, changed = conv_repo.upsert_conversation(
            account_id=account_id,
            source_conversation_id=conv.source_conversation_id,
            title=conv.title,
            content_hash=merged_hash,
            collection_status=status,
            source_url=conv.source_url,
            source_created_at=conv.source_created_at,
            source_updated_at=conv.source_updated_at,
            raw_payload=merged_raw_payload,
        )
        if changed:
            conv_repo.replace_messages_from(
                conversation_id=conv_row.id,
                start_sequence=len(kept_collected),
                messages=[
                    MessageInput(
                        role=msg.role,
                        content=msg.content,
                        sequence_number=msg.sequence_number,
                        content_hash=msg.content_hash,
                        source_message_id=msg.source_message_id,
                        source_timestamp=msg.source_timestamp,
                    )
                    for msg in reindexed_tail
                ],
            )
            job_repo.create(
                job_type=JobType.EXTRACT_KNOWLEDGE,
                account_id=account_id,
                conversation_id=conv_row.id,
            )
        return changed

    def _persist_account_result(
        self, account: AccountConfig, result: AccountCollectionResult
    ) -> AccountPersistStats:
        new_or_changed = 0
        unchanged = 0
        incremental_count = 0

        with self._session_factory() as session, session.begin():
            account_row = AccountRepository(session).upsert(
                account_key=account.account_key,
                platform=account.platform,
                display_name=account.display_name,
                enabled=account.enabled,
            )
            conv_repo = ConversationRepository(session)
            job_repo = JobRepository(session)

            for conv in result.conversations:
                if conv.is_incremental and conv.source_conversation_id is not None:
                    existing = conv_repo.get_by_source_id(
                        account_id=account_row.id,
                        source_conversation_id=conv.source_conversation_id,
                    )
                    if existing is not None:
                        incremental_count += 1
                        changed = self._persist_incremental_conversation(
                            conv_repo=conv_repo,
                            job_repo=job_repo,
                            account_id=account_row.id,
                            existing=existing,
                            conv=conv,
                            status=result.status,
                        )
                        if changed:
                            new_or_changed += 1
                        else:
                            unchanged += 1
                        continue

                conv_row, changed = conv_repo.upsert_conversation(
                    account_id=account_row.id,
                    source_conversation_id=conv.source_conversation_id,
                    title=conv.title,
                    content_hash=conv.content_hash,
                    collection_status=result.status,
                    source_url=conv.source_url,
                    source_created_at=conv.source_created_at,
                    source_updated_at=conv.source_updated_at,
                    raw_payload=conv.raw_payload,
                )
                if changed:
                    new_or_changed += 1
                    conv_repo.replace_messages(
                        conversation_id=conv_row.id,
                        messages=[
                            MessageInput(
                                role=msg.role,
                                content=msg.content,
                                sequence_number=msg.sequence_number,
                                content_hash=msg.content_hash,
                                source_message_id=msg.source_message_id,
                                source_timestamp=msg.source_timestamp,
                            )
                            for msg in conv.messages
                        ],
                    )
                    job_repo.create(
                        job_type=JobType.EXTRACT_KNOWLEDGE,
                        account_id=account_row.id,
                        conversation_id=conv_row.id,
                    )
                else:
                    unchanged += 1

            if result.status == CollectionStatus.COLLECTED:
                CheckpointRepository(session).upsert(
                    scope="collector",
                    scope_key=account.account_key,
                    checkpoint_value=utc_now().isoformat(),
                )
            else:
                session.add(
                    SystemEvent(
                        level="WARNING"
                        if result.status == CollectionStatus.PARTIAL
                        else "ERROR",
                        event_type="collection_issue",
                        message=(
                            f"Collection for {account.account_key} ended with "
                            f"status={result.status.value}"
                        ),
                        metadata_json={
                            "account_key": account.account_key,
                            "status": result.status.value,
                            "error": result.error_message,
                            "diagnostic_path": (
                                str(result.diagnostic_path) if result.diagnostic_path else None
                            ),
                        },
                    )
                )

        return AccountPersistStats(
            account_key=account.account_key,
            status=result.status,
            fetched_count=len(result.conversations),
            new_or_changed_count=new_or_changed,
            unchanged_count=unchanged,
            incremental_count=incremental_count,
            error_message=result.error_message,
            diagnostic_path=str(result.diagnostic_path) if result.diagnostic_path else None,
        )

