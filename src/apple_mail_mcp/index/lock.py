"""Cross-process single-writer lock for the index database.

SQLite's WAL mode serializes writes at the storage layer, but it cannot
stop two *processes* from each running reconciliation and a file watcher
against the same database — they treat each other's writes as drift and
revert them in a ping-pong loop (#106). Claude Desktop spawns every MCP
server twice, so this is the default deployment, not an edge case.

IndexLock is an advisory ``fcntl.flock`` on a lockfile next to the
database. The process holding it is the sole index writer; other server
instances run index-passive and periodically retry (promotion). The
kernel releases the lock when the holding process exits or crashes, so
there is no stale-lockfile cleanup.

A process holds the lock only while it is the one writing: a server
whose sync cannot read the Mail store, or that has finished its startup
sync and runs no watcher, releases it so another instance or a CLI
command can write. The holder records its pid and start time in the
lockfile, which ``holder()`` reads back for ``status`` and for the
message a CLI command prints when it cannot get the lock.

The lock is per-database (keyed on the db path), so a custom
``APPLE_MAIL_INDEX_PATH`` gets its own lock. It is orthogonal to the
``read_only`` server flag, which gates JXA mail mutations — an
index-passive instance still performs mail actions normally.
"""

import contextlib
import fcntl
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import TracebackType

logger = logging.getLogger(__name__)

# Poll interval for the blocking acquire (flock has no native timeout).
_POLL_INTERVAL_SEC = 0.2


@dataclass(frozen=True)
class LockHolder:
    """The process that currently holds the index writer lock.

    ``pid`` and ``since`` are None when the holder did not record them
    (the lockfile is empty or unreadable).
    """

    pid: int | None = None
    since: str | None = None

    def describe(self) -> str:
        """Short text for status output and error messages."""
        if self.pid is None:
            return "another process"
        if self.since:
            return f"pid {self.pid} (since {self.since})"
        return f"pid {self.pid}"


class IndexLock:
    """Advisory exclusive lock on ``<db_path>.lock``.

    The open file descriptor IS the lock: flock is tied to the open
    file description, so the instance must be kept alive for as long
    as the lock is held — dropping the last reference closes the fd
    and silently releases the lock.
    """

    def __init__(self, db_path: Path):
        self.lock_path = db_path.parent / (db_path.name + ".lock")
        self._fd: int | None = None

    @property
    def locked(self) -> bool:
        """Whether this instance currently holds the lock."""
        return self._fd is not None

    def try_acquire(self) -> bool:
        """Attempt to acquire the lock without blocking.

        Returns True if acquired (or already held by this instance),
        False if another process holds it.
        """
        if self._fd is not None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        self._write_holder(fd)
        return True

    @staticmethod
    def _write_holder(fd: int) -> None:
        """Record this process in the lockfile. Best-effort: the flock
        is the lock, the contents are only diagnostics."""
        since = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n{since}\n".encode(), 0)

    def holder(self) -> LockHolder | None:
        """Who holds the lock right now, or None if nobody does.

        Probes with a non-blocking shared lock, which succeeds only
        when no process holds the exclusive one, and releases it at
        once. A contender that tries to acquire during that instant
        loses that attempt and wins its next retry.
        """
        try:
            fd = os.open(self.lock_path, os.O_RDONLY)
        except OSError:
            return None
        try:
            if self._fd is None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    pass  # held exclusively by another process
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    return None
            try:
                lines = os.pread(fd, 256, 0).decode().splitlines()
                return LockHolder(
                    pid=int(lines[0]),
                    since=lines[1] if len(lines) > 1 else None,
                )
            except (OSError, ValueError, IndexError):
                return LockHolder()
        finally:
            os.close(fd)

    def acquire(self, timeout: float) -> bool:
        """Acquire the lock, waiting up to ``timeout`` seconds.

        flock offers blocking or instant-fail but no timeout, so this
        polls ``try_acquire`` until the deadline. Returns True on
        success, False on timeout.
        """
        deadline = time.monotonic() + timeout
        while True:
            if self.try_acquire():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_INTERVAL_SEC)

    def release(self) -> None:
        """Release the lock. Safe to call when not held.

        Closing the fd both unlocks and frees the descriptor; the
        lockfile itself is left in place for the next contender.
        """
        if self._fd is None:
            return
        with contextlib.suppress(OSError):
            os.ftruncate(self._fd, 0)
        os.close(self._fd)
        self._fd = None

    def __enter__(self) -> "IndexLock":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
