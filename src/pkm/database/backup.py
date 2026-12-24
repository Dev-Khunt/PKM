"""Safe online SQLite backup, verification, retention, and restore utilities."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from pkm.database.session import resolve_sqlite_path
from pkm.utils.dates import utc_now


def verify_sqlite_backup(backup_path: Path) -> bool:
    """Verify a SQLite file passes `PRAGMA integrity_check` in read-only mode."""
    if not backup_path.is_file() or backup_path.stat().st_size == 0:
        return False

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True, timeout=5.0)
        rows = conn.execute("PRAGMA integrity_check;").fetchall()
        return len(rows) == 1 and str(rows[0][0]).lower() == "ok"
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def prune_old_backups(
    backup_dir: Path,
    *,
    stem: str,
    suffix: str,
    keep_latest: int,
    protected: Path | None = None,
) -> list[Path]:
    """Delete oldest backup files beyond `keep_latest`, returning pruned paths."""
    if keep_latest <= 0 or not backup_dir.is_dir():
        return []

    candidates = sorted(
        (
            path
            for path in backup_dir.glob(f"{stem}_*{suffix}")
            if path.is_file() and not path.name.endswith(".tmp")
        ),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    if protected is not None and protected in candidates:
        candidates.remove(protected)
        candidates.insert(0, protected)

    to_remove = candidates[keep_latest:]
    removed: list[Path] = []
    for path in to_remove:
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            pass
    return removed


def _unique_backup_path(backup_dir: Path, stem: str, suffix: str) -> Path:
    timestamp = utc_now().strftime("%Y%m%dT%H%M%S_%fZ")
    candidate = backup_dir / f"{stem}_{timestamp}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = backup_dir / f"{stem}_{timestamp}_{counter:02d}{suffix}"
        counter += 1
    return candidate


def backup_sqlite_db(
    database_url: str,
    backup_dir: Path,
    *,
    keep_latest: int | None = 14,
    verify: bool = True,
) -> Path:
    """Create, verify, and retain a consistent online backup of a WAL-mode SQLite database."""
    source_path = resolve_sqlite_path(database_url)
    if source_path is None:
        raise ValueError(f"Online backup requires a file-backed SQLite URL, got: {database_url}")
    if not source_path.exists():
        raise FileNotFoundError(f"SQLite database file not found: {source_path}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(backup_dir, 0o700)

    dest_path = _unique_backup_path(backup_dir, source_path.stem, source_path.suffix)
    temp_path = dest_path.with_name(f"{dest_path.name}.tmp")

    source_conn = sqlite3.connect(source_path, timeout=5.0)
    dest_conn = sqlite3.connect(temp_path)
    try:
        with dest_conn:
            source_conn.backup(dest_conn)
    except Exception:
        dest_conn.close()
        source_conn.close()
        temp_path.unlink(missing_ok=True)
        raise
    else:
        dest_conn.close()
        source_conn.close()

    if verify and not verify_sqlite_backup(temp_path):
        temp_path.unlink(missing_ok=True)
        raise RuntimeError(f"SQLite backup failed PRAGMA integrity_check: {dest_path}")

    if os.name == "posix":
        os.chmod(temp_path, 0o600)
    os.replace(temp_path, dest_path)

    if keep_latest is not None and keep_latest > 0:
        prune_old_backups(
            backup_dir,
            stem=source_path.stem,
            suffix=source_path.suffix,
            keep_latest=keep_latest,
            protected=dest_path,
        )

    return dest_path


def restore_sqlite_backup(
    backup_path: Path,
    database_url: str,
    *,
    create_safety_copy: bool = True,
) -> Path:
    """Safely restore a verified SQLite backup into the target database path."""
    if not verify_sqlite_backup(backup_path):
        raise ValueError(f"Refusing to restore invalid or corrupt SQLite backup: {backup_path}")

    target_path = resolve_sqlite_path(database_url)
    if target_path is None:
        raise ValueError(f"Restore requires a file-backed SQLite URL, got: {database_url}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(target_path.parent, 0o700)

    if create_safety_copy and target_path.exists():
        safety_ts = utc_now().strftime("%Y%m%dT%H%M%SZ")
        safety_path = target_path.with_name(
            f"{target_path.stem}.pre_restore_{safety_ts}{target_path.suffix}"
        )
        try:
            src_conn = sqlite3.connect(target_path, timeout=5.0)
            safety_conn = sqlite3.connect(safety_path)
            try:
                with safety_conn:
                    src_conn.backup(safety_conn)
            finally:
                safety_conn.close()
                src_conn.close()
            if os.name == "posix" and safety_path.exists():
                os.chmod(safety_path, 0o600)
        except sqlite3.Error:
            # Target may already be corrupted; remove partial safety copy and proceed with restore.
            safety_path.unlink(missing_ok=True)

    staging_path = target_path.with_name(f"{target_path.name}.restore.tmp")
    src_backup = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True, timeout=5.0)
    dst_staging = sqlite3.connect(staging_path)
    try:
        with dst_staging:
            src_backup.backup(dst_staging)
    except Exception:
        dst_staging.close()
        src_backup.close()
        staging_path.unlink(missing_ok=True)
        raise
    else:
        dst_staging.close()
        src_backup.close()

    if not verify_sqlite_backup(staging_path):
        staging_path.unlink(missing_ok=True)
        raise RuntimeError(f"Staged restore failed PRAGMA integrity_check: {staging_path}")

    if os.name == "posix":
        os.chmod(staging_path, 0o600)

    # Clear stale WAL/SHM sidecars before swapping in the verified restored DB file.
    for suffix in ("-wal", "-shm"):
        Path(f"{target_path}{suffix}").unlink(missing_ok=True)

    os.replace(staging_path, target_path)
    if not verify_sqlite_backup(target_path):
        raise RuntimeError(f"Restored SQLite database failed integrity check: {target_path}")
    return target_path
