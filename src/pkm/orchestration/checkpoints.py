"""Checkpoint persistence helpers for orchestration milestones."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from pkm.database.repositories.operations import CheckpointRepository
from pkm.utils.dates import utc_now

DAILY_RUN_CHECKPOINT_SCOPE = "daily_run"
SHEETS_SYNC_CHECKPOINT_SCOPE = "sheets_sync"


class OrchestrationCheckpoints:
    """Persist lightweight JSON orchestration checkpoints in short SQLite transactions."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def save_daily_run(
        self,
        *,
        run_id: str,
        status: str,
        collected_count: int,
        processed_count: int,
        failed_count: int,
        synced_count: int,
    ) -> None:
        """Persist latest daily run outcome marker."""
        payload = json.dumps(
            {
                "run_id": run_id,
                "status": status,
                "collected_count": collected_count,
                "processed_count": processed_count,
                "failed_count": failed_count,
                "synced_count": synced_count,
                "updated_at": utc_now().isoformat(),
            },
            sort_keys=True,
        )
        with self._session_factory() as session, session.begin():
            CheckpointRepository(session).upsert(
                scope=DAILY_RUN_CHECKPOINT_SCOPE,
                scope_key="latest",
                checkpoint_value=payload,
            )

    def save_sheets_sync(
        self,
        *,
        status: str,
        rows_updated: int,
        rows_appended: int,
        jobs_failed: int,
    ) -> None:
        """Persist latest Google Sheets sync milestone."""
        payload = json.dumps(
            {
                "status": status,
                "rows_updated": rows_updated,
                "rows_appended": rows_appended,
                "jobs_failed": jobs_failed,
                "updated_at": utc_now().isoformat(),
            },
            sort_keys=True,
        )
        with self._session_factory() as session, session.begin():
            CheckpointRepository(session).upsert(
                scope=SHEETS_SYNC_CHECKPOINT_SCOPE,
                scope_key="google_sheets",
                checkpoint_value=payload,
            )

    def get_latest(self, *, scope: str, scope_key: str) -> dict[str, Any] | None:
        """Read and decode a JSON checkpoint if present."""
        with self._session_factory() as session:
            row = CheckpointRepository(session).get(scope=scope, scope_key=scope_key)
            if row is None:
                return None
            try:
                decoded = json.loads(row.checkpoint_value)
            except ValueError:
                return None
            return decoded if isinstance(decoded, dict) else None
