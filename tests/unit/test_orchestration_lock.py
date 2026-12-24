"""Unit tests for POSIX ProcessLock and systemd unit configuration."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from pkm.domain.exceptions import RunLockError
from pkm.orchestration.lock import ProcessLock


def test_process_lock_prevents_concurrent_runs_and_enforces_owner_only_perms(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "locks" / "pkm-daily.lock"

    lock_a = ProcessLock(lock_path)
    lock_b = ProcessLock(lock_path)

    with lock_a:
        assert lock_path.exists()
        content = lock_path.read_text(encoding="utf-8")
        assert f"pid={os.getpid()}" in content
        if os.name == "posix":
            file_mode = stat.S_IMODE(lock_path.stat().st_mode)
            dir_mode = stat.S_IMODE(lock_path.parent.stat().st_mode)
            assert file_mode == 0o600
            assert dir_mode == 0o700

        with pytest.raises(RunLockError):
            lock_b.acquire()

    # Once released, a new acquisition succeeds immediately.
    with lock_b:
        assert lock_path.exists()


def test_systemd_unit_files_configure_11am_persistent_secure_timer() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    service_file = repo_root / "scripts" / "systemd" / "pkm-daily.service"
    timer_file = repo_root / "scripts" / "systemd" / "pkm-daily.timer"

    assert service_file.is_file()
    assert timer_file.is_file()

    service_text = service_file.read_text(encoding="utf-8")
    timer_text = timer_file.read_text(encoding="utf-8")

    assert "Type=oneshot" in service_text
    assert "pkm run daily" in service_text
    assert "UMask=0077" in service_text

    assert "OnCalendar=*-*-* 11:00:00" in timer_text
    assert "Persistent=true" in timer_text
    assert "Unit=pkm-daily.service" in timer_text
