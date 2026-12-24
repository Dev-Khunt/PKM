"""POSIX flock-based process lock to prevent overlapping PKM runs."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import Self

from pkm.domain.exceptions import RunLockError
from pkm.utils.dates import utc_now

DEFAULT_LOCK_PATH = Path("./data/pkm-daily.lock")


class ProcessLock:
    """Non-blocking exclusive POSIX file lock (`flock`) with owner-only permissions."""

    def __init__(self, lock_path: Path = DEFAULT_LOCK_PATH) -> None:
        self._lock_path = lock_path
        self._fd: int | None = None

    @property
    def lock_path(self) -> Path:
        """Return the resolved path to the lockfile."""
        return self._lock_path

    def acquire(self) -> None:
        """Acquire an exclusive non-blocking lock or raise RunLockError immediately."""
        if self._fd is not None:
            return

        parent = self._lock_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass

        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC

        fd = os.open(self._lock_path, flags, 0o600)
        if os.name == "posix":
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise RunLockError(
                f"Another PKM run is already in progress (lock held: {self._lock_path})."
            ) from exc
        except OSError as exc:
            os.close(fd)
            raise RunLockError(
                f"Unable to acquire PKM run lock at {self._lock_path}: {exc}"
            ) from exc

        # Record owning PID and UTC timestamp for operational troubleshooting.
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            payload = f"pid={os.getpid()}\nacquired_at={utc_now().isoformat()}\n".encode()
            os.write(fd, payload)
        except OSError:
            pass

        self._fd = fd

    def release(self) -> None:
        """Release the flock and close the descriptor without unlinking the lock inode."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()
