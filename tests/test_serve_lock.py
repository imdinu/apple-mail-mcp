"""The index writer lock is held only by a process that is writing.

Covers the serve path's lock lifecycle (#130, #122), the CLI commands
that need the lock (#133), and what `status` and `sync` report.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from apple_mail_mcp.index.lock import IndexLock, LockHolder

SRC = Path(__file__).parent.parent / "src"


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _manager(tmp_path: Path, *, has_index: bool = True) -> MagicMock:
    manager = MagicMock()
    manager.has_index.return_value = has_index
    manager.db_path = tmp_path / "index.db"
    manager.index_writer = True
    manager.last_sync_blocked = None
    manager.sync_updates.return_value = 0
    manager.start_watcher.return_value = True
    return manager


def _serve(manager: MagicMock, *, watch: bool, during, retry: float = 0.05):
    """Run ``_run_serve`` with ``during(manager)`` standing in for the
    blocking ``mcp.run()``."""
    mock_mcp = MagicMock()
    mock_mcp.run.side_effect = lambda: during(manager)
    with (
        patch(
            "apple_mail_mcp.index.IndexManager.get_instance",
            return_value=manager,
        ),
        patch("apple_mail_mcp.server.mcp", mock_mcp),
        patch("apple_mail_mcp.server._cleanup_old_attachments"),
        patch(
            "apple_mail_mcp.config.get_lock_retry_seconds",
            return_value=retry,
        ),
    ):
        from apple_mail_mcp.cli import _run_serve

        _run_serve(watch=watch)


def _lock_is_free(db_path: Path) -> bool:
    probe = IndexLock(db_path)
    free = probe.try_acquire()
    probe.release()
    return free


@pytest.fixture(autouse=True)
def _reset_sync_blocked_warning():
    import apple_mail_mcp.cli as cli

    cli._sync_blocked_warned = False
    yield
    cli._sync_blocked_warned = False


class TestWriterStandsDown:
    def test_blocked_sync_releases_the_lock(self, tmp_path, capsys):
        """No Full Disk Access: the holder must not starve the others,
        and must not start a watcher it cannot feed (#130)."""
        manager = _manager(tmp_path)

        def blocked_sync():
            manager.last_sync_blocked = "permission"
            return 0

        manager.sync_updates.side_effect = blocked_sync
        state = {}

        def during(m):
            state["released"] = _wait_for(lambda: _lock_is_free(m.db_path))
            state["index_writer"] = m.index_writer

        _serve(manager, watch=True, during=during)

        assert state == {"released": True, "index_writer": False}
        manager.start_watcher.assert_not_called()
        err = capsys.readouterr().err
        assert "Full Disk Access" in err
        assert "Released the index writer lock" in err

    def test_blocked_instance_stops_contending(self, tmp_path):
        """A grant only reaches a restarted process, so a blocked
        instance does not take the lock back."""
        manager = _manager(tmp_path)

        def blocked_sync():
            manager.last_sync_blocked = "permission"
            return 0

        manager.sync_updates.side_effect = blocked_sync

        def during(m):
            assert _wait_for(lambda: _lock_is_free(m.db_path))
            time.sleep(0.3)  # several retry intervals
            assert _lock_is_free(m.db_path)

        _serve(manager, watch=True, during=during)
        assert manager.sync_updates.call_count == 1

    def test_no_watch_releases_after_startup_sync(self, tmp_path):
        """Nothing writes after the startup sync, so CLI commands and
        other instances can (#122)."""
        manager = _manager(tmp_path)
        manager.sync_updates.return_value = 4
        state = {}

        def during(m):
            state["released"] = _wait_for(lambda: _lock_is_free(m.db_path))
            state["index_writer"] = m.index_writer

        _serve(manager, watch=False, during=during)

        assert state == {"released": True, "index_writer": False}
        manager.sync_updates.assert_called_once()
        manager.start_watcher.assert_not_called()

    def test_watch_keeps_the_lock(self, tmp_path):
        manager = _manager(tmp_path)
        state = {}

        def during(m):
            assert _wait_for(lambda: m.start_watcher.called)
            time.sleep(0.05)
            state["free"] = _lock_is_free(m.db_path)
            state["index_writer"] = m.index_writer
            state["holder"] = IndexLock(m.db_path).holder()

        _serve(manager, watch=True, during=during)

        assert state["free"] is False
        assert state["index_writer"] is True
        assert state["holder"].pid == os.getpid()

    def test_watcher_that_fails_to_start_releases(self, tmp_path):
        manager = _manager(tmp_path)
        manager.start_watcher.side_effect = RuntimeError("no watchfiles")
        state = {}

        def during(m):
            state["released"] = _wait_for(lambda: _lock_is_free(m.db_path))

        _serve(manager, watch=True, during=during)
        assert state["released"] is True
        assert manager.index_writer is False

    def test_failed_sync_still_starts_the_watcher(self, tmp_path, capsys):
        manager = _manager(tmp_path)
        manager.sync_updates.side_effect = RuntimeError("boom")
        state = {}

        def during(m):
            assert _wait_for(lambda: m.start_watcher.called)
            time.sleep(0.05)
            state["free"] = _lock_is_free(m.db_path)

        _serve(manager, watch=True, during=during)
        assert state["free"] is False
        assert "Background sync failed: boom" in capsys.readouterr().err


class TestPromotion:
    def test_passive_watch_instance_takes_over(self, tmp_path):
        manager = _manager(tmp_path)
        holder = IndexLock(manager.db_path)
        assert holder.try_acquire()
        state = {}

        def during(m):
            time.sleep(0.15)
            state["passive"] = m.index_writer is False
            state["synced_early"] = m.sync_updates.called
            holder.release()
            state["promoted"] = _wait_for(lambda: m.start_watcher.called)
            time.sleep(0.05)
            state["holds"] = not _lock_is_free(m.db_path)
            state["index_writer"] = m.index_writer

        try:
            _serve(manager, watch=True, during=during)
        finally:
            holder.release()

        assert state == {
            "passive": True,
            "synced_early": False,
            "promoted": True,
            "holds": True,
            "index_writer": True,
        }

    def test_passive_no_watch_instance_syncs_once_then_releases(self, tmp_path):
        manager = _manager(tmp_path)
        holder = IndexLock(manager.db_path)
        assert holder.try_acquire()

        def during(m):
            holder.release()
            assert _wait_for(lambda: m.sync_updates.called)
            assert _wait_for(lambda: _lock_is_free(m.db_path))
            time.sleep(0.3)  # several retry intervals

        try:
            _serve(manager, watch=False, during=during)
        finally:
            holder.release()

        assert manager.sync_updates.call_count == 1
        assert manager.index_writer is False

    def test_server_picks_up_an_index_built_later(self, tmp_path):
        manager = _manager(tmp_path, has_index=False)
        state = {}

        def during(m):
            time.sleep(0.15)
            state["idle"] = not m.sync_updates.called and _lock_is_free(
                m.db_path
            )
            m.has_index.return_value = True
            state["synced"] = _wait_for(lambda: m.start_watcher.called)

        _serve(manager, watch=True, during=during)
        assert state == {"idle": True, "synced": True}


class TestLockHolder:
    def test_nobody_holds_a_free_lock(self, tmp_path):
        db = tmp_path / "index.db"
        assert IndexLock(db).holder() is None  # no lockfile yet
        lock = IndexLock(db)
        assert lock.try_acquire()
        lock.release()
        assert IndexLock(db).holder() is None

    def test_holder_is_named_with_pid_and_start(self, tmp_path):
        db = tmp_path / "index.db"
        lock = IndexLock(db)
        assert lock.try_acquire()
        try:
            for holder in (IndexLock(db).holder(), lock.holder()):
                assert holder is not None
                assert holder.pid == os.getpid()
                assert holder.since is not None
                prefix = f"pid {os.getpid()} (since "
                assert holder.describe().startswith(prefix)
        finally:
            lock.release()

    def test_probe_does_not_take_the_lock(self, tmp_path):
        db = tmp_path / "index.db"
        lock = IndexLock(db)
        assert lock.try_acquire()
        lock.release()
        assert IndexLock(db).holder() is None
        assert _lock_is_free(db)

    def test_holder_that_recorded_nothing(self, tmp_path):
        """A lock held with an empty lockfile is still reported."""
        import fcntl

        db = tmp_path / "index.db"
        fd = os.open(IndexLock(db).lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            holder = IndexLock(db).holder()
            assert holder == LockHolder()
            assert holder.describe() == "another process"
        finally:
            os.close(fd)


class TestCliNeedsTheLock:
    """index / rebuild / sync exit 1 when they cannot get the lock (#133)."""

    @pytest.fixture
    def held(self, tmp_path, monkeypatch):
        db = tmp_path / "index.db"
        db.write_bytes(b"")  # has_index() is a file check
        monkeypatch.setenv("APPLE_MAIL_INDEX_PATH", str(db))
        import apple_mail_mcp.cli as cli

        monkeypatch.setattr(cli, "_CLI_LOCK_TIMEOUT_SEC", 0.3)
        lock = IndexLock(db)
        assert lock.try_acquire()
        yield db
        lock.release()

    @pytest.mark.parametrize("command", ["index", "rebuild", "sync"])
    def test_exits_1_and_names_the_holder(self, held, capsys, command):
        from apple_mail_mcp.cli import app

        with pytest.raises(SystemExit) as exc:
            app([command], exit_on_error=False)

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert f"held by pid {os.getpid()}" in err
        assert held.read_bytes() == b""  # nothing was written

    def test_exit_status_of_a_real_process(self, tmp_path):
        db = tmp_path / "index.db"
        lock = IndexLock(db)
        assert lock.try_acquire()
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys, apple_mail_mcp.cli as c;"
                    "c._CLI_LOCK_TIMEOUT_SEC = 0.3;"
                    "sys.argv = ['apple-mail-mcp', 'index'];"
                    "c.main()",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    **os.environ,
                    "PYTHONPATH": str(SRC),
                    "APPLE_MAIL_INDEX_PATH": str(db),
                    "HOME": str(tmp_path),
                },
            )
        finally:
            lock.release()

        assert proc.returncode == 1, proc.stderr
        assert "index writer lock is held by pid" in proc.stderr
        assert "Building search index" not in proc.stdout


class TestSyncCommand:
    def _run(self, manager, capsys):
        from apple_mail_mcp.cli import app

        code = 0
        with patch("apple_mail_mcp.index.IndexManager", return_value=manager):
            try:
                app(["sync"], exit_on_error=False)
            except SystemExit as e:
                code = e.code
        out = capsys.readouterr()
        return code, out.out, out.err

    def test_reports_counts(self, tmp_path, capsys):
        from apple_mail_mcp.index.sync import SyncResult

        manager = _manager(tmp_path)
        manager.sync_updates.return_value = 6
        manager.last_sync_result = SyncResult(
            added=3, deleted=2, moved=1, errors=1
        )
        code, out, _ = self._run(manager, capsys)
        assert code == 0
        assert "3 added, 2 deleted, 1 moved" in out
        assert "1 file(s) could not be parsed" in out
        assert _lock_is_free(manager.db_path)

    def test_up_to_date(self, tmp_path, capsys):
        from apple_mail_mcp.index.sync import SyncResult

        manager = _manager(tmp_path)
        manager.last_sync_result = SyncResult(
            added=0, deleted=0, moved=0, errors=0
        )
        code, out, _ = self._run(manager, capsys)
        assert code == 0
        assert "already up to date" in out

    def test_blocked_sync_exits_1(self, tmp_path, capsys):
        manager = _manager(tmp_path)
        manager.last_sync_blocked = "permission"
        code, out, err = self._run(manager, capsys)
        assert code == 1
        assert "Full Disk Access" in err
        assert "up to date" not in out

    def test_no_index_exits_1(self, tmp_path, capsys):
        manager = _manager(tmp_path, has_index=False)
        code, _, err = self._run(manager, capsys)
        assert code == 1
        assert "apple-mail-mcp index" in err
        manager.sync_updates.assert_not_called()


class TestStatusNamesTheWriter:
    @pytest.fixture
    def index(self, tmp_path, monkeypatch):
        from apple_mail_mcp.index.schema import init_database

        db = tmp_path / "index.db"
        init_database(db).close()
        monkeypatch.setenv("APPLE_MAIL_INDEX_PATH", str(db))
        return db

    def _status(self, capsys) -> str:
        from apple_mail_mcp.cli import app

        with pytest.raises(SystemExit) as exc:
            app(["status"], exit_on_error=False)
        assert exc.value.code == 0
        return capsys.readouterr().out

    def test_no_writer(self, index, capsys):
        assert "Writer:       none" in self._status(capsys)

    def test_writer_is_named(self, index, capsys):
        lock = IndexLock(index)
        assert lock.try_acquire()
        try:
            out = self._status(capsys)
        finally:
            lock.release()
        assert f"Writer:       pid {os.getpid()} (since " in out

    def test_unreadable_mail_store_is_reported(self, index, capsys):
        with patch(
            "apple_mail_mcp.index.disk.find_mail_directory",
            side_effect=PermissionError("denied"),
        ):
            out = self._status(capsys)
        assert "Mail store:   not readable from this terminal" in out

    def _make_stale(self, index, monkeypatch):
        import sqlite3

        monkeypatch.setenv("APPLE_MAIL_INDEX_STALENESS_HOURS", "24")
        conn = sqlite3.connect(index)
        conn.execute(
            "INSERT INTO sync_state (account, mailbox, last_sync, "
            "message_count) VALUES ('_global', '_sync', "
            "'2020-01-01T00:00:00', 0)"
        )
        conn.commit()
        conn.close()

    def test_old_sync_without_a_writer_warns(self, index, capsys, monkeypatch):
        self._make_stale(index, monkeypatch)
        assert "⚠ Index is stale." in self._status(capsys)

    def test_old_sync_with_a_writer_does_not_warn(
        self, index, capsys, monkeypatch
    ):
        self._make_stale(index, monkeypatch)
        lock = IndexLock(index)
        assert lock.try_acquire()
        try:
            out = self._status(capsys)
        finally:
            lock.release()
        assert "Index is stale" not in out
