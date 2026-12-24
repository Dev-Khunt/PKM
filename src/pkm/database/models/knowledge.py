"""ORM models for extracted knowledge items and provenance links."""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pkm.database.base import Base
from pkm.utils.dates import utc_now
from pkm.utils.ids import new_id


class KnowledgeItem(Base):
    """Durable, self-contained knowledge note stored in SQLite."""

    __tablename__ = "knowledge_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("know"))
    title: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    subcategory: Mapped[str | None] = mapped_column(String(128), nullable=True)
    knowledge_type: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    detailed_explanation: Mapped[str] = mapped_column(Text, nullable=False)
    key_takeaways: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    practical_applications: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    learning_status: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    model_used: Mapped[str] = mapped_column(String(128), nullable=False)
    first_captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    last_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    sources: Mapped[list["KnowledgeSource"]] = relationship(
        back_populates="knowledge_item", cascade="all, delete-orphan"
    )


class KnowledgeSource(Base):
    """Provenance link connecting a knowledge item to source conversations/messages."""

    __tablename__ = "knowledge_sources"
    __table_args__ = (
        Index(
            "uq_knowledge_sources_with_message",
            "knowledge_item_id",
            "conversation_id",
            "message_id",
            unique=True,
            sqlite_where=text("message_id IS NOT NULL"),
        ),
        Index(
            "uq_knowledge_sources_without_message",
            "knowledge_item_id",
            "conversation_id",
            unique=True,
            sqlite_where=text("message_id IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ksrc"))
    knowledge_item_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("knowledge_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    conversation_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    message_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    source_role: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    knowledge_item: Mapped[KnowledgeItem] = relationship(back_populates="sources")

