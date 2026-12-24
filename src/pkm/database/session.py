"""Synchronous SQLAlchemy engine, session factory, and SQLite PRAGMA setup."""

import os
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker


def resolve_sqlite_path(database_url: str) -> Path | None:
    """Return the filesystem path for a SQLite database URL, or None for in-memory DBs."""
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return None
    db_name = url.database
    if not db_name or db_name == ":memory:":
        return None
    return Path(db_name)


def _restrict_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX hosts (best-effort)."""
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def ensure_sqlite_parent_dir(database_url: str) -> None:
    """Create the parent directory for a file-backed SQLite database with owner-only perms."""
    sqlite_path = resolve_sqlite_path(database_url)
    if sqlite_path is not None:
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        _restrict_permissions(sqlite_path.parent, 0o700)
        if sqlite_path.exists():
            _restrict_permissions(sqlite_path, 0o600)

def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    """Apply required SQLite reliability and integrity PRAGMAs on each connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
    finally:
        cursor.close()


def create_db_engine(database_url: str) -> Engine:
    """Create a synchronous SQLAlchemy engine configured for SQLite WAL mode."""
    ensure_sqlite_parent_dir(database_url)
    engine = create_engine(database_url, future=True)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _configure_sqlite_connection)
        sqlite_path = resolve_sqlite_path(database_url)
        if sqlite_path is not None and sqlite_path.exists():
            _restrict_permissions(sqlite_path, 0o600)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a configured sessionmaker bound to the given engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
