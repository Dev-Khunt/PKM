"""Repository for collected conversations and ordered messages."""

from dataclasses import dataclass
from datetime import datetime
from typing import cast

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from pkm.database.models.sources import Conversation, Message
from pkm.domain.enums import CollectionStatus, MessageRole, ProcessingStatus
from pkm.utils.dates import utc_now


@dataclass(frozen=True, slots=True)
class MessageInput:
    """Normalized message payload passed to ConversationRepository."""

    role: MessageRole
    content: str
    sequence_number: int
    content_hash: str
    source_message_id: str | None = None
    source_timestamp: datetime | None = None


@dataclass(frozen=True, slots=True)
class MessageAnchorRow:
    """Lightweight fingerprint of a stored message returned by ConversationRepository."""

    sequence_number: int
    role: MessageRole
    content_hash: str
    source_message_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConversationAnchorRow:
    """Persisted conversation metadata and tail message anchors for incremental collection."""

    source_conversation_id: str
    title: str
    content_hash: str
    message_count: int
    tail_messages: tuple[MessageAnchorRow, ...]


class ConversationRepository:
    """Data access helpers for `conversations` and `messages`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, conversation_id: str) -> Conversation | None:
        """Fetch a conversation by internal primary key."""
        return self._session.get(Conversation, conversation_id)

    def get_by_source_id(
        self, *, account_id: str, source_conversation_id: str
    ) -> Conversation | None:
        """Fetch a conversation by account and external source ID."""
        stmt = select(Conversation).where(
            Conversation.account_id == account_id,
            Conversation.source_conversation_id == source_conversation_id,
        )
        return self._session.scalar(stmt)

    def upsert_conversation(
        self,
        *,
        account_id: str,
        title: str,
        content_hash: str,
        collection_status: CollectionStatus,
        source_conversation_id: str | None = None,
        source_url: str | None = None,
        source_created_at: datetime | None = None,
        source_updated_at: datetime | None = None,
        raw_payload: str | None = None,
    ) -> tuple[Conversation, bool]:
        """Insert or update a conversation. Returns `(conversation, content_changed)`."""
        now = utc_now()
        existing = (
            self.get_by_source_id(
                account_id=account_id, source_conversation_id=source_conversation_id
            )
            if source_conversation_id is not None
            else None
        )

        if existing is not None:
            content_changed = existing.content_hash != content_hash
            existing.title = title
            existing.source_url = source_url
            existing.source_created_at = source_created_at
            existing.source_updated_at = source_updated_at
            existing.last_collected_at = now
            existing.collection_status = collection_status.value
            existing.raw_payload = raw_payload
            if content_changed:
                existing.content_hash = content_hash
                existing.processing_status = ProcessingStatus.PENDING.value
            self._session.flush()
            return existing, content_changed

        conversation = Conversation(
            account_id=account_id,
            source_conversation_id=source_conversation_id,
            title=title,
            source_url=source_url,
            source_created_at=source_created_at,
            source_updated_at=source_updated_at,
            first_collected_at=now,
            last_collected_at=now,
            content_hash=content_hash,
            collection_status=collection_status.value,
            processing_status=ProcessingStatus.PENDING.value,
            raw_payload=raw_payload,
        )
        self._session.add(conversation)
        self._session.flush()
        return conversation, True

    def replace_messages(
        self, *, conversation_id: str, messages: list[MessageInput]
    ) -> list[Message]:
        """Replace ordered messages for a conversation when its content changes."""
        self._session.execute(
            delete(Message).where(Message.conversation_id == conversation_id)
        )
        self._session.flush()

        created: list[Message] = []
        for item in messages:
            msg = Message(
                conversation_id=conversation_id,
                source_message_id=item.source_message_id,
                role=item.role.value,
                content=item.content,
                sequence_number=item.sequence_number,
                source_timestamp=item.source_timestamp,
                content_hash=item.content_hash,
            )
            self._session.add(msg)
            created.append(msg)
        self._session.flush()
        return created

    def list_messages(self, *, conversation_id: str) -> list[Message]:
        """Fetch all persisted messages for a conversation ordered by sequence number."""
        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.sequence_number.asc())
        )
        return list(self._session.scalars(stmt))

    def touch_unchanged_conversation(
        self,
        conversation: Conversation,
        *,
        collection_status: CollectionStatus,
        source_url: str | None = None,
    ) -> Conversation:
        """Update collection timestamp/status without modifying content or processing state."""
        conversation.last_collected_at = utc_now()
        conversation.collection_status = collection_status.value
        if source_url is not None:
            conversation.source_url = source_url
        self._session.flush()
        return conversation

    def replace_messages_from(
        self,
        *,
        conversation_id: str,
        start_sequence: int,
        messages: list[MessageInput],
    ) -> list[Message]:
        """Delete messages at or after `start_sequence` and insert replacements."""
        self._session.execute(
            delete(Message).where(
                Message.conversation_id == conversation_id,
                Message.sequence_number >= start_sequence,
            )
        )
        self._session.flush()

        created: list[Message] = []
        for item in messages:
            msg = Message(
                conversation_id=conversation_id,
                source_message_id=item.source_message_id,
                role=item.role.value,
                content=item.content,
                sequence_number=item.sequence_number,
                source_timestamp=item.source_timestamp,
                content_hash=item.content_hash,
            )
            self._session.add(msg)
            created.append(msg)
        self._session.flush()
        return created

    def get_conversation_anchors(
        self, *, account_id: str, tail_size: int = 2
    ) -> dict[str, ConversationAnchorRow]:
        """Load tail message anchors and counts for all keyed conversations in an account."""
        conv_stmt = select(
            Conversation.id,
            Conversation.source_conversation_id,
            Conversation.title,
            Conversation.content_hash,
        ).where(
            Conversation.account_id == account_id,
            Conversation.source_conversation_id.is_not(None),
        )
        conv_rows = self._session.execute(conv_stmt).all()
        if not conv_rows:
            return {}

        ranked_subq = (
            select(
                Message.conversation_id.label("conversation_id"),
                Message.sequence_number.label("sequence_number"),
                Message.role.label("role"),
                Message.source_message_id.label("source_message_id"),
                Message.content_hash.label("content_hash"),
                func.row_number()
                .over(
                    partition_by=Message.conversation_id,
                    order_by=Message.sequence_number.desc(),
                )
                .label("rn"),
                func.count()
                .over(partition_by=Message.conversation_id)
                .label("msg_count"),
            )
            .join(Conversation, Message.conversation_id == Conversation.id)
            .where(
                Conversation.account_id == account_id,
                Conversation.source_conversation_id.is_not(None),
            )
            .subquery()
        )
        tail_stmt = select(
            ranked_subq.c.conversation_id,
            ranked_subq.c.sequence_number,
            ranked_subq.c.role,
            ranked_subq.c.source_message_id,
            ranked_subq.c.content_hash,
            ranked_subq.c.msg_count,
        ).where(ranked_subq.c.rn <= tail_size)

        tails_by_conv_id: dict[str, list[MessageAnchorRow]] = {}
        counts_by_conv_id: dict[str, int] = {}
        for conv_id, seq_num, role_val, src_msg_id, content_hash, msg_count in (
            self._session.execute(tail_stmt).all()
        ):
            tails_by_conv_id.setdefault(str(conv_id), []).append(
                MessageAnchorRow(
                    sequence_number=cast(int, seq_num),
                    role=MessageRole(str(role_val)),
                    content_hash=str(content_hash),
                    source_message_id=str(src_msg_id) if src_msg_id is not None else None,
                )
            )
            counts_by_conv_id[str(conv_id)] = cast(int, msg_count)

        anchors: dict[str, ConversationAnchorRow] = {}
        for conv_id, source_conv_id, title, content_hash in conv_rows:
            if source_conv_id is None:
                continue
            conv_id_str = str(conv_id)
            tail_rows = sorted(
                tails_by_conv_id.get(conv_id_str, []),
                key=lambda item: item.sequence_number,
            )
            anchors[str(source_conv_id)] = ConversationAnchorRow(
                source_conversation_id=str(source_conv_id),
                title=str(title),
                content_hash=str(content_hash),
                message_count=counts_by_conv_id.get(conv_id_str, 0),
                tail_messages=tuple(tail_rows),
            )
        return anchors

    def list_by_processing_status(
        self, status: ProcessingStatus, *, limit: int = 100
    ) -> list[Conversation]:
        """Fetch conversations awaiting or matching a processing status."""
        stmt = (
            select(Conversation)
            .where(Conversation.processing_status == status.value)
            .order_by(Conversation.last_collected_at.asc())
            .limit(limit)
        )
        return list(self._session.scalars(stmt))

    def update_processing_status(
        self, conversation_id: str, status: ProcessingStatus
    ) -> Conversation | None:
        """Update a conversation's processing lifecycle status."""
        conversation = self.get_by_id(conversation_id)
        if conversation is None:
            return None
        conversation.processing_status = status.value
        self._session.flush()
        return conversation

