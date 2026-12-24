"""Integration tests for SQLite WAL setup, Alembic migrations, repositories, and backups."""

import sqlite3
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from typer.testing import CliRunner

from pkm.database.backup import backup_sqlite_db
from pkm.database.models.sources import Message
from pkm.database.repositories import (
    AccountRepository,
    CheckpointRepository,
    ConversationRepository,
    JobRepository,
    KnowledgeRepository,
    MessageInput,
    RunRepository,
)
from pkm.database.session import create_db_engine, create_session_factory
from pkm.domain.enums import (
    CollectionStatus,
    JobStatus,
    JobType,
    KnowledgeType,
    LearningStatus,
    MessageRole,
    Platform,
    ProcessingStatus,
    RunStatus,
    SyncStatus,
)
from pkm.main import app


def _migrate_temp_db(db_path: Path) -> str:
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")
    return db_url


def test_alembic_creates_all_v1_tables_and_wal_pragmas(tmp_path: Path) -> None:
    """Alembic upgrade creates all 11 tables and engine enforces WAL, timeout, and FKs."""
    db_path = tmp_path / "nested" / "pkm.db"
    db_url = _migrate_temp_db(db_path)

    engine = create_db_engine(db_url)
    try:
        tables = set(inspect(engine).get_table_names())
        expected = {
            "accounts",
            "ai_usage",
            "alembic_version",
            "checkpoints",
            "conversations",
            "daily_runs",
            "knowledge_items",
            "knowledge_sources",
            "messages",
            "processing_jobs",
            "sync_jobs",
            "system_events",
        }
        assert expected.issubset(tables)

        with engine.connect() as conn:
            journal_mode = conn.execute(text("PRAGMA journal_mode;")).scalar_one()
            busy_timeout = conn.execute(text("PRAGMA busy_timeout;")).scalar_one()
            foreign_keys = conn.execute(text("PRAGMA foreign_keys;")).scalar_one()

        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 5000
        assert int(foreign_keys) == 1
    finally:
        engine.dispose()


def test_foreign_key_enforcement_rejects_orphan_message(tmp_path: Path) -> None:
    """Inserting a message referencing a non-existent conversation must fail."""
    db_url = _migrate_temp_db(tmp_path / "fk.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            session.add(
                Message(
                    conversation_id="missing_conv_id",
                    role=MessageRole.USER.value,
                    content="hello",
                    sequence_number=0,
                    content_hash="abc",
                )
            )
            with pytest.raises(IntegrityError):
                session.flush()
            session.rollback()
    finally:
        engine.dispose()


def test_conversation_upsert_and_hash_change_detection(tmp_path: Path) -> None:
    """Re-upserting unchanged conversation returns changed=False; new hash resets pending."""
    db_url = _migrate_temp_db(tmp_path / "conv.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session, session.begin():
            accounts = AccountRepository(session)
            acc = accounts.upsert(
                account_key="account_a",
                platform=Platform.CHATGPT,
                display_name="Personal A",
            )
            convs = ConversationRepository(session)
            conv, changed = convs.upsert_conversation(
                account_id=acc.id,
                source_conversation_id="src-1",
                title="Python GIL",
                content_hash="hash-v1",
                collection_status=CollectionStatus.COLLECTED,
            )
            assert changed is True
            convs.replace_messages(
                conversation_id=conv.id,
                messages=[
                    MessageInput(
                        role=MessageRole.USER,
                        content="Explain the GIL",
                        sequence_number=0,
                        content_hash="m1",
                        source_message_id="msg-1",
                    )
                ],
            )
            conv.processing_status = ProcessingStatus.PROCESSED.value

        with session_factory() as session, session.begin():
            accounts = AccountRepository(session)
            acc = accounts.get_by_key("account_a")
            assert acc is not None
            convs = ConversationRepository(session)

            same_conv, changed_again = convs.upsert_conversation(
                account_id=acc.id,
                source_conversation_id="src-1",
                title="Python GIL",
                content_hash="hash-v1",
                collection_status=CollectionStatus.COLLECTED,
            )
            assert changed_again is False
            assert same_conv.processing_status == ProcessingStatus.PROCESSED.value

            updated_conv, changed_v2 = convs.upsert_conversation(
                account_id=acc.id,
                source_conversation_id="src-1",
                title="Python GIL (Updated)",
                content_hash="hash-v2",
                collection_status=CollectionStatus.COLLECTED,
            )
            assert changed_v2 is True
            assert updated_conv.processing_status == ProcessingStatus.PENDING.value
    finally:
        engine.dispose()


def test_knowledge_sources_idempotent_with_null_message_id(tmp_path: Path) -> None:
    """Partial unique index prevents duplicate conversation-level source links."""
    db_url = _migrate_temp_db(tmp_path / "know.db")
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session, session.begin():
            acc = AccountRepository(session).upsert(
                account_key="account_a",
                platform=Platform.CHATGPT,
                display_name="Personal A",
            )
            conv, _ = ConversationRepository(session).upsert_conversation(
                account_id=acc.id,
                source_conversation_id="src-2",
                title="SQLite WAL",
                content_hash="h1",
                collection_status=CollectionStatus.COLLECTED,
            )
            know_repo = KnowledgeRepository(session)
            item = know_repo.create_item(
                title="SQLite WAL Mode",
                category="Technical Knowledge",
                subcategory="Databases",
                knowledge_type=KnowledgeType.CONCEPT,
                summary="WAL enables concurrent reads during writes.",
                detailed_explanation="Write-Ahead Logging appends changes to a -wal file.",
                key_takeaways=["Readers do not block writers"],
                practical_applications=["Local SQLite apps"],
                learning_status=LearningStatus.UNDERSTOOD,
                confidence=0.9,
                content_hash="kh1",
                schema_version="1.0",
                prompt_version="v1",
                model_used="openai/gpt-oss-120b",
            )
            link1 = know_repo.link_source(
                knowledge_item_id=item.id,
                conversation_id=conv.id,
                source_role=MessageRole.ASSISTANT,
                message_id=None,
            )
            link2 = know_repo.link_source(
                knowledge_item_id=item.id,
                conversation_id=conv.id,
                source_role=MessageRole.ASSISTANT,
                message_id=None,
            )
            assert link1.id == link2.id

            sync_job = know_repo.enqueue_sync_job(entity_id=item.id)
            assert sync_job.status == SyncStatus.PENDING.value
            assert len(know_repo.list_pending_sync_jobs()) == 1
    finally:
        engine.dispose()


def test_checkpoints_jobs_runs_and_online_backup(tmp_path: Path) -> None:
    """Operational repositories and sqlite3.Connection.backup() preserve WAL data."""
    db_path = tmp_path / "ops.db"
    db_url = _migrate_temp_db(db_path)
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session, session.begin():
            ckpt = CheckpointRepository(session).upsert(
                scope="collector", scope_key="account_a", checkpoint_value="2026-12-10T00:00:00Z"
            )
            assert ckpt.checkpoint_value == "2026-12-10T00:00:00Z"

            job = JobRepository(session).create(job_type=JobType.EXTRACT_KNOWLEDGE)
            assert job.status == JobStatus.PENDING.value

            acc = AccountRepository(session).upsert(
                account_key="account_a",
                platform=Platform.CHATGPT,
                display_name="Personal A",
            )
            conv, _ = ConversationRepository(session).upsert_conversation(
                account_id=acc.id,
                source_conversation_id="dedup-job-src",
                title="Dedup Job Test",
                content_hash="dh1",
                collection_status=CollectionStatus.COLLECTED,
            )
            j1 = JobRepository(session).create(
                job_type=JobType.EXTRACT_KNOWLEDGE,
                account_id=acc.id,
                conversation_id=conv.id,
            )
            j2 = JobRepository(session).create(
                job_type=JobType.EXTRACT_KNOWLEDGE,
                account_id=acc.id,
                conversation_id=conv.id,
            )
            assert j1.id == j2.id

            run = RunRepository(session).create_run()
            assert run.status == RunStatus.RUNNING.value

        backup_path = backup_sqlite_db(db_url, tmp_path / "backups")
        assert backup_path.exists()

        conn = sqlite3.connect(backup_path)
        try:
            row = conn.execute(
                "SELECT checkpoint_value FROM checkpoints WHERE scope_key = 'account_a'"
            ).fetchone()
            assert row is not None
            assert row[0] == "2026-12-10T00:00:00Z"
        finally:
            conn.close()
    finally:
        engine.dispose()


def test_cli_db_upgrade_and_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`pkm db upgrade` and `pkm backup` work end-to-end via Typer CLI."""
    db_path = tmp_path / "cli_pkm.db"
    backup_dir = tmp_path / "cli_backups"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")

    runner = CliRunner()
    upgrade_res = runner.invoke(app, ["db", "upgrade"])
    assert upgrade_res.exit_code == 0
    assert "Database migrated to head." in upgrade_res.stdout
    assert db_path.exists()

    backup_res = runner.invoke(app, ["backup", "--backup-dir", str(backup_dir)])
    assert backup_res.exit_code == 0
    assert "Backup created:" in backup_res.stdout
    assert len(list(backup_dir.glob("cli_pkm_*.db"))) == 1
