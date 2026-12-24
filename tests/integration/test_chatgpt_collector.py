"""Integration tests for CollectionService persistence, isolation, and idempotency."""

import json
from collections.abc import Mapping
from pathlib import Path

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select
from typer.testing import CliRunner

from pkm.collectors.base import (
    AccountCollectionResult,
    CollectedConversation,
    CollectedMessage,
    Collector,
    StoredConversationAnchor,
    build_raw_payload,
    compute_conversation_hash,
    sha256_text,
)
from pkm.collectors.service import CollectionService
from pkm.config.settings import AccountConfig
from pkm.database.models.operations import ProcessingJob, SystemEvent
from pkm.database.models.sources import Message
from pkm.database.repositories import CheckpointRepository, ConversationRepository
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import CollectionStatus, MessageRole, Platform
from pkm.main import app


def _setup_db(db_path: Path) -> str:
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")
    return db_url


class _StubCollector(Collector):
    def __init__(self, responses: dict[str, AccountCollectionResult]) -> None:
        self._responses = responses
        self.received_anchors: list[Mapping[str, StoredConversationAnchor] | None] = []

    def authenticate(self, account: AccountConfig) -> None:
        return None

    def collect_recent(
        self,
        account: AccountConfig,
        *,
        top_n: int,
        known_conversations: Mapping[str, StoredConversationAnchor] | None = None,
    ) -> AccountCollectionResult:
        self.received_anchors.append(known_conversations)
        return self._responses[account.account_key]


def _make_conversation(conv_id: str, title: str, text: str) -> CollectedConversation:
    msg = CollectedMessage(
        role=MessageRole.USER,
        content=text,
        sequence_number=0,
        source_message_id=f"{conv_id}-m0",
        content_hash=sha256_text(text),
    )
    return CollectedConversation(
        source_conversation_id=conv_id,
        title=title,
        source_url=f"https://chatgpt.com/c/{conv_id}",
        messages=[msg],
        raw_payload="{}",
        content_hash=compute_conversation_hash(title, [msg]),
    )


def test_collection_service_isolates_account_failure_and_preserves_idempotency(
    tmp_path: Path,
) -> None:
    """Account A auth failure must not block Account B or re-enqueue unchanged chats."""
    db_url = _setup_db(tmp_path / "collect.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)

    acc_a = AccountConfig(
        account_key="account_a",
        platform=Platform.CHATGPT,
        display_name="Account A",
        profile_dir=tmp_path / "prof_a",
    )
    acc_b = AccountConfig(
        account_key="account_b",
        platform=Platform.CHATGPT,
        display_name="Account B",
        profile_dir=tmp_path / "prof_b",
    )

    conv_b1 = _make_conversation("chat-b1", "Python Packaging", "How does uv work?")
    collector = _StubCollector(
        {
            "account_a": AccountCollectionResult(
                account_key="account_a",
                status=CollectionStatus.AUTH_REQUIRED,
                error_message="Login required",
                diagnostic_path=tmp_path / "diag_a",
            ),
            "account_b": AccountCollectionResult(
                account_key="account_b",
                status=CollectionStatus.COLLECTED,
                conversations=[conv_b1],
            ),
        }
    )

    try:
        service = CollectionService(
            session_factory=session_factory,
            collectors={Platform.CHATGPT: collector},
        )
        summary = service.collect_accounts([acc_a, acc_b], top_n=5)

        assert summary.has_failures is True
        assert summary.accounts[0].status == CollectionStatus.AUTH_REQUIRED
        assert summary.accounts[1].status == CollectionStatus.COLLECTED
        assert summary.accounts[1].new_or_changed_count == 1

        with session_factory() as session:
            ckpt_repo = CheckpointRepository(session)
            assert ckpt_repo.get(scope="collector", scope_key="account_a") is None
            assert ckpt_repo.get(scope="collector", scope_key="account_b") is not None

            events = list(session.scalars(select(SystemEvent)))
            assert len(events) == 1
            assert events[0].event_type == "collection_issue"

            jobs_first = list(session.scalars(select(ProcessingJob)))
            assert len(jobs_first) == 1

        # Second run with identical content for Account B must not enqueue a second job.
        summary_2 = service.collect_accounts([acc_b], top_n=5)
        assert summary_2.accounts[0].new_or_changed_count == 0
        assert summary_2.accounts[0].unchanged_count == 1

        with session_factory() as session:
            jobs_second = list(session.scalars(select(ProcessingJob)))
            assert len(jobs_second) == 1

        # Third run with updated content marks changed while reusing the pending job idempotently.
        conv_b1_v2 = _make_conversation(
            "chat-b1", "Python Packaging", "How does uv work with workspaces?"
        )
        collector._responses["account_b"] = AccountCollectionResult(
            account_key="account_b",
            status=CollectionStatus.COLLECTED,
            conversations=[conv_b1_v2],
        )
        summary_3 = service.collect_accounts([acc_b], top_n=5)
        assert summary_3.accounts[0].new_or_changed_count == 1

        with session_factory() as session:
            jobs_third = list(session.scalars(select(ProcessingJob)))
            assert len(jobs_third) == 1
            conv_repo = ConversationRepository(session)
            stored = conv_repo.list_by_processing_status
            assert callable(stored)
    finally:
        engine.dispose()


def test_cli_auth_rejects_unknown_account() -> None:
    """`pkm auth unknown` exits cleanly with parameter error."""
    runner = CliRunner()
    result = runner.invoke(app, ["auth", "unknown_account"])

    assert result.exit_code != 0
    assert "Unknown account_key" in result.output


def _make_multi_msg_conversation(
    conv_id: str, title: str, items: list[tuple[MessageRole, str, str]]
) -> CollectedConversation:
    messages = [
        CollectedMessage(
            role=role,
            content=text,
            sequence_number=idx,
            source_message_id=msg_id,
            content_hash=sha256_text(f"{role.value}:{text}"),
        )
        for idx, (role, text, msg_id) in enumerate(items)
    ]
    return CollectedConversation(
        source_conversation_id=conv_id,
        title=title,
        source_url=f"https://chatgpt.com/c/{conv_id}",
        messages=messages,
        raw_payload=build_raw_payload(
            source_conversation_id=conv_id,
            source_url=f"https://chatgpt.com/c/{conv_id}",
            title=title,
            messages=messages,
        ),
        content_hash=compute_conversation_hash(title, messages),
    )


def test_collection_service_incremental_anchor_unchanged_append_and_tail_update(
    tmp_path: Path,
) -> None:
    """Incremental runs preserve prefix Message IDs, raw_payload, and honor --full-refresh."""
    db_url = _setup_db(tmp_path / "inc_collect.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    account = AccountConfig(
        account_key="account_a",
        platform=Platform.CHATGPT,
        display_name="Account A",
        profile_dir=tmp_path / "prof_a",
    )

    initial_items = [
        (MessageRole.USER, "Q1", "m1"),
        (MessageRole.ASSISTANT, "A1", "m2"),
        (MessageRole.USER, "Q2", "m3"),
        (MessageRole.ASSISTANT, "A2", "m4"),
    ]
    full_v1 = _make_multi_msg_conversation("chat-inc", "Deep Work", initial_items)
    collector = _StubCollector(
        {
            "account_a": AccountCollectionResult(
                account_key="account_a",
                status=CollectionStatus.COLLECTED,
                conversations=[full_v1],
            )
        }
    )

    try:
        service = CollectionService(
            session_factory=session_factory,
            collectors={Platform.CHATGPT: collector},
        )

        # 1. Initial full collection (4 messages).
        s1 = service.collect_accounts([account], top_n=5)
        assert s1.accounts[0].new_or_changed_count == 1
        assert s1.accounts[0].incremental_count == 0
        assert collector.received_anchors[-1] == {}

        with session_factory() as session:
            msgs_v1 = list(
                session.scalars(select(Message).order_by(Message.sequence_number.asc()))
            )
            ids_v1 = [m.id for m in msgs_v1]
            assert len(ids_v1) == 4

        # 2. Second run receives tail anchor and returns unchanged incremental shortcut.
        collector._responses["account_a"] = AccountCollectionResult(
            account_key="account_a",
            status=CollectionStatus.COLLECTED,
            conversations=[
                CollectedConversation(
                    source_conversation_id="chat-inc",
                    title="Deep Work",
                    source_url="https://chatgpt.com/c/chat-inc",
                    messages=[],
                    raw_payload=None,
                    content_hash=full_v1.content_hash,
                    is_incremental=True,
                    matched_prefix_count=4,
                )
            ],
        )
        s2 = service.collect_accounts([account], top_n=5)
        passed_anchors = collector.received_anchors[-1]
        assert passed_anchors is not None
        assert passed_anchors["chat-inc"].message_count == 4
        assert [m.source_message_id for m in passed_anchors["chat-inc"].tail_messages] == [
            "m3",
            "m4",
        ]
        assert s2.accounts[0].unchanged_count == 1
        assert s2.accounts[0].new_or_changed_count == 0
        assert s2.accounts[0].incremental_count == 1

        with session_factory() as session:
            conv_repo = ConversationRepository(session)
            stored = list(session.scalars(select(Message).order_by(Message.sequence_number.asc())))
            assert [m.id for m in stored] == ids_v1
            conv_row = conv_repo.get_by_id(stored[0].conversation_id)
            assert conv_row is not None
            assert conv_row.raw_payload == full_v1.raw_payload
            assert len(list(session.scalars(select(ProcessingJob)))) == 1

        # 3. Third run appends 2 new messages; first 4 Message.ids must remain intact.
        appended_tail = [
            CollectedMessage(
                role=MessageRole.USER,
                content="Q3",
                sequence_number=0,
                source_message_id="m5",
                content_hash=sha256_text("user:Q3"),
            ),
            CollectedMessage(
                role=MessageRole.ASSISTANT,
                content="A3 draft",
                sequence_number=1,
                source_message_id="m6",
                content_hash=sha256_text("assistant:A3 draft"),
            ),
        ]
        collector._responses["account_a"] = AccountCollectionResult(
            account_key="account_a",
            status=CollectionStatus.COLLECTED,
            conversations=[
                CollectedConversation(
                    source_conversation_id="chat-inc",
                    title="Deep Work",
                    source_url="https://chatgpt.com/c/chat-inc",
                    messages=appended_tail,
                    raw_payload=None,
                    content_hash="",
                    is_incremental=True,
                    matched_prefix_count=4,
                )
            ],
        )
        s3 = service.collect_accounts([account], top_n=5)
        assert s3.accounts[0].new_or_changed_count == 1
        assert s3.accounts[0].incremental_count == 1

        expected_full_v3 = _make_multi_msg_conversation(
            "chat-inc",
            "Deep Work",
            [
                *initial_items,
                (MessageRole.USER, "Q3", "m5"),
                (MessageRole.ASSISTANT, "A3 draft", "m6"),
            ],
        )
        with session_factory() as session:
            msgs_v3 = list(
                session.scalars(select(Message).order_by(Message.sequence_number.asc()))
            )
            assert len(msgs_v3) == 6
            assert [m.sequence_number for m in msgs_v3] == [0, 1, 2, 3, 4, 5]
            assert [m.id for m in msgs_v3[:4]] == ids_v1
            ids_v3 = [m.id for m in msgs_v3]
            conv_row = ConversationRepository(session).get_by_id(msgs_v3[0].conversation_id)
            assert conv_row is not None
            assert conv_row.content_hash == expected_full_v3.content_hash
            assert conv_row.raw_payload is not None
            assert json.loads(conv_row.raw_payload) == json.loads(
                expected_full_v3.raw_payload or "{}"
            )
            assert len(list(session.scalars(select(ProcessingJob)))) == 1

        # 4. Fourth run replaces only message #5 (regenerated assistant reply).
        collector._responses["account_a"] = AccountCollectionResult(
            account_key="account_a",
            status=CollectionStatus.COLLECTED,
            conversations=[
                CollectedConversation(
                    source_conversation_id="chat-inc",
                    title="Deep Work",
                    source_url="https://chatgpt.com/c/chat-inc",
                    messages=[
                        CollectedMessage(
                            role=MessageRole.ASSISTANT,
                            content="A3 final",
                            sequence_number=0,
                            source_message_id="m6",
                            content_hash=sha256_text("assistant:A3 final"),
                        )
                    ],
                    raw_payload=None,
                    content_hash="",
                    is_incremental=True,
                    matched_prefix_count=5,
                )
            ],
        )
        s4 = service.collect_accounts([account], top_n=5)
        assert s4.accounts[0].new_or_changed_count == 1
        assert s4.accounts[0].incremental_count == 1

        with session_factory() as session:
            msgs_v4 = list(
                session.scalars(select(Message).order_by(Message.sequence_number.asc()))
            )
            assert len(msgs_v4) == 6
            assert [m.id for m in msgs_v4[:5]] == ids_v3[:5]
            assert msgs_v4[5].content == "A3 final"
            assert len(list(session.scalars(select(ProcessingJob)))) == 1

        # 5. Fifth run with full_refresh=True passes known_conversations=None.
        collector._responses["account_a"] = AccountCollectionResult(
            account_key="account_a",
            status=CollectionStatus.COLLECTED,
            conversations=[full_v1],
        )
        service.collect_accounts([account], top_n=5, full_refresh=True)
        assert collector.received_anchors[-1] is None
    finally:
        engine.dispose()

