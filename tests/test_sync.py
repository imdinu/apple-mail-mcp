"""Tests for disk-based sync functionality (v0.4.0)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from apple_mail_mcp.index.disk import get_disk_inventory
from apple_mail_mcp.index.schema import SCHEMA_VERSION, get_schema_sql
from apple_mail_mcp.index.sync import (
    SyncResult,
    get_db_inventory,
    sync_from_disk,
)
from apple_mail_mcp.index.watcher import PATH_PATTERN


class TestWatcherPathPattern:
    """Tests for watcher PATH_PATTERN regex (#39)."""

    def test_matches_regular_emlx(self):
        path = (
            "/Users/x/Library/Mail/V10/acc/INBOX.mbox/Data/1/Messages/"
            "12345.emlx"
        )
        m = PATH_PATTERN.search(path)
        assert m is not None
        assert m.group(1) == "acc"
        assert m.group(2) == "INBOX"
        assert m.group(3) == "12345"

    def test_matches_partial_emlx(self):
        path = (
            "/Users/x/Library/Mail/V10/acc/INBOX.mbox/Data/1/Messages/"
            "67301.partial.emlx"
        )
        m = PATH_PATTERN.search(path)
        assert m is not None
        assert m.group(1) == "acc"
        assert m.group(2) == "INBOX"
        assert m.group(3) == "67301"

    def test_rejects_non_emlx(self):
        path = (
            "/Users/x/Library/Mail/V10/acc/INBOX.mbox/Data/1/Messages/12345.txt"
        )
        assert PATH_PATTERN.search(path) is None


class TestSyncResult:
    """Tests for SyncResult dataclass."""

    def test_total_changes(self):
        result = SyncResult(added=5, deleted=3, moved=2, errors=1)
        assert result.total_changes == 10  # 5 + 3 + 2

    def test_zero_changes(self):
        result = SyncResult(added=0, deleted=0, moved=0, errors=0)
        assert result.total_changes == 0


class TestGetDbInventory:
    """Tests for database inventory function."""

    def test_empty_database(self, temp_db: sqlite3.Connection):
        inventory = get_db_inventory(temp_db)
        assert inventory == {}

    def test_returns_email_paths(self, temp_db: sqlite3.Connection):
        # Insert emails with paths
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (1, 'acc1', 'INBOX', 'Test', '/path/to/1.emlx')"""
        )
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (2, 'acc1', 'INBOX', 'Test2', '/path/to/2.emlx')"""
        )
        temp_db.commit()

        inventory = get_db_inventory(temp_db)
        assert len(inventory) == 2
        assert inventory[("acc1", "INBOX", 1)] == "/path/to/1.emlx"
        assert inventory[("acc1", "INBOX", 2)] == "/path/to/2.emlx"

    def test_handles_null_paths(self, temp_db: sqlite3.Connection):
        # Insert email without path (legacy data)
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject)
               VALUES (1, 'acc1', 'INBOX', 'Test')"""
        )
        temp_db.commit()

        inventory = get_db_inventory(temp_db)
        assert inventory[("acc1", "INBOX", 1)] == ""


class TestGetDiskInventory:
    """Tests for disk inventory scanning."""

    def test_empty_directory(self, tmp_path: Path):
        mail_dir = tmp_path / "V10"
        mail_dir.mkdir()
        inventory = get_disk_inventory(mail_dir)
        assert inventory == {}

    def test_finds_emlx_files(self, tmp_path: Path):
        # Create mail directory structure
        mail_dir = tmp_path / "V10"
        mbox = mail_dir / "account-uuid" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)

        # Create emlx files
        (mbox / "12345.emlx").write_bytes(b"test")
        (mbox / "67890.emlx").write_bytes(b"test")

        inventory = get_disk_inventory(mail_dir)
        assert len(inventory) == 2
        assert ("account-uuid", "INBOX", 12345) in inventory
        assert ("account-uuid", "INBOX", 67890) in inventory

    def test_includes_partial_files(self, tmp_path: Path):
        """Partial .emlx files are now indexed (#39)."""
        mail_dir = tmp_path / "V10"
        mbox = mail_dir / "acc" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)

        # Create normal and partial files (same message ID)
        (mbox / "12345.emlx").write_bytes(b"test")
        (mbox / "12345.partial.emlx").write_bytes(b"partial")

        inventory = get_disk_inventory(mail_dir)
        # Both map to the same (acc, INBOX, 12345) key — last one wins
        assert ("acc", "INBOX", 12345) in inventory

    def test_handles_nested_mbox_structure(self, tmp_path: Path):
        mail_dir = tmp_path / "V10"
        # Deep nesting: acc/Folder.mbox/Subfolder.mbox/Data/Messages/
        mbox = (
            mail_dir
            / "acc"
            / "Folder.mbox"
            / "Subfolder.mbox"
            / "Data"
            / "Messages"
        )
        mbox.mkdir(parents=True)
        (mbox / "1.emlx").write_bytes(b"test")

        inventory = get_disk_inventory(mail_dir)
        assert len(inventory) == 1


class TestSyncFromDisk:
    """Tests for disk-based state reconciliation."""

    @pytest.fixture
    def sync_db(self, tmp_path: Path):
        """Create a database for sync testing."""
        db_path = tmp_path / "sync_test.db"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(get_schema_sql())
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
        yield conn
        conn.close()

    @pytest.fixture
    def mail_dir(self, tmp_path: Path) -> Path:
        """Create a mock mail directory."""
        mail_dir = tmp_path / "Mail" / "V10"
        mail_dir.mkdir(parents=True)
        return mail_dir

    def _create_emlx(
        self, mail_dir: Path, account: str, mailbox: str, msg_id: int
    ) -> Path:
        """Helper to create a valid emlx file."""
        mbox = mail_dir / account / f"{mailbox}.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True, exist_ok=True)

        # Create minimal valid emlx
        emlx_path = mbox / f"{msg_id}.emlx"
        content = b"100\nFrom: test@test.com\nSubject: Test\n\nBody text"
        emlx_path.write_bytes(content)
        return emlx_path

    def test_sync_empty_both(self, sync_db: sqlite3.Connection, mail_dir: Path):
        """Sync with empty DB and empty disk should be no-op."""
        result = sync_from_disk(sync_db, mail_dir)
        assert result.added == 0
        assert result.deleted == 0
        assert result.moved == 0

    def test_sync_detects_new_emails(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """New files on disk should be added to DB."""
        self._create_emlx(mail_dir, "acc1", "INBOX", 1001)
        self._create_emlx(mail_dir, "acc1", "INBOX", 1002)

        result = sync_from_disk(sync_db, mail_dir)
        assert result.added == 2
        assert result.deleted == 0

        # Verify in DB
        cursor = sync_db.execute("SELECT COUNT(*) FROM emails")
        assert cursor.fetchone()[0] == 2

    def test_sync_names_mailboxes_before_storing_messages(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """While rows are still arriving, "INBOX" must already resolve
        to itself and not to the child that happened to come first."""
        from apple_mail_mcp.index import disk
        from apple_mail_mcp.index.mailbox_resolver import resolve_for_search

        self._create_emlx(mail_dir, "acc1", "INBOX", 1)
        self._create_emlx(mail_dir, "acc1", "INBOX.mbox/Junk", 2)

        seen: list[list[str]] = []
        real_parse = disk.parse_emlx

        def parse(path, *args, **kwargs):
            seen.append(resolve_for_search(sync_db, "INBOX"))
            return real_parse(path, *args, **kwargs)

        with patch.object(disk, "parse_emlx", parse):
            result = sync_from_disk(sync_db, mail_dir)

        assert result.added == 2
        assert seen == [["INBOX"], ["INBOX"]]

    def test_sync_forgets_mailboxes_that_are_gone(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        gone = self._create_emlx(mail_dir, "acc1", "Old", 1)
        self._create_emlx(mail_dir, "acc1", "INBOX", 2)
        sync_from_disk(sync_db, mail_dir)
        gone.unlink()

        sync_from_disk(sync_db, mail_dir)

        known = {
            row[0]
            for row in sync_db.execute(
                "SELECT mailbox FROM sync_state WHERE account = 'acc1'"
            )
        }
        assert known == {"INBOX"}

    def test_sync_detects_deleted_emails(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """Emails in DB but not on disk should be deleted."""
        # Pre-populate DB with an email that doesn't exist on disk
        sync_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (999, 'ghost', 'INBOX', 'Deleted', '/gone.emlx')"""
        )
        sync_db.commit()

        result = sync_from_disk(sync_db, mail_dir)
        assert result.deleted == 1

        # Verify removed from DB
        cursor = sync_db.execute("SELECT COUNT(*) FROM emails")
        assert cursor.fetchone()[0] == 0

    def test_sync_detects_moved_emails(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """Emails with changed paths should be updated."""
        # Create file at new location
        new_path = self._create_emlx(mail_dir, "acc1", "Archive", 1001)

        # Pre-populate DB with old path
        sync_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (1001, 'acc1', 'Archive', 'Moved', '/old/path.emlx')"""
        )
        sync_db.commit()

        result = sync_from_disk(sync_db, mail_dir)
        assert result.moved == 1

        # Verify path updated
        cursor = sync_db.execute(
            "SELECT emlx_path FROM emails WHERE message_id = 1001"
        )
        assert str(new_path) in cursor.fetchone()[0]

    def test_moved_email_is_reread(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """A renamed file (NNN.partial.emlx → NNN.emlx) is parsed again:
        the row takes the new content and the old attachment rows go."""
        sync_db.execute("PRAGMA foreign_keys=ON")
        mbox = mail_dir / "acc1" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)
        mime = (
            b"From: a@example.com\nSubject: Full message\n"
            b'Content-Type: multipart/mixed; boundary="B"\n\n'
            b"--B\nContent-Type: text/plain\n\nfull body\n"
            b'--B\nContent-Type: application/pdf; name="new.pdf"\n'
            b'Content-Disposition: attachment; filename="new.pdf"\n'
            b"Content-Transfer-Encoding: base64\n\nQUJD\n--B--\n"
        )
        new_path = mbox / "2002.emlx"
        new_path.write_bytes(f"{len(mime)}\n".encode() + mime)

        old_path = str(mbox / "2002.partial.emlx")
        cursor = sync_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, content, emlx_path,
                attachment_count)
               VALUES (2002, 'acc1', 'INBOX', 'Partial', 'old body', ?, 1)""",
            (old_path,),
        )
        sync_db.execute(
            "INSERT INTO attachments (email_rowid, filename) VALUES (?, ?)",
            (cursor.lastrowid, "stale.bin"),
        )
        sync_db.commit()

        result = sync_from_disk(sync_db, mail_dir)
        assert (result.added, result.deleted, result.moved) == (0, 0, 1)

        row = sync_db.execute(
            "SELECT rowid, subject, content, emlx_path, attachment_count "
            "FROM emails WHERE message_id = 2002"
        ).fetchone()
        assert row["subject"] == "Full message"
        assert "full body" in row["content"]
        assert row["emlx_path"] == str(new_path)
        assert row["attachment_count"] == 1
        names = [
            r[0] for r in sync_db.execute("SELECT filename FROM attachments")
        ]
        assert names == ["new.pdf"]
        hits = sync_db.execute(
            "SELECT COUNT(*) FROM emails_fts WHERE emails_fts MATCH 'full'"
        ).fetchone()[0]
        assert hits == 1

    def test_moved_email_that_no_longer_parses_keeps_its_content(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        mbox = mail_dir / "acc1" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)
        new_path = mbox / "2003.emlx"
        new_path.write_bytes(b"not-a-byte-count\ngarbage")
        sync_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, emlx_path)
               VALUES (2003, 'acc1', 'INBOX', 'Kept', '/old/2003.partial.emlx')"""
        )
        sync_db.commit()

        result = sync_from_disk(sync_db, mail_dir)
        assert result.moved == 1
        row = sync_db.execute(
            "SELECT subject, emlx_path FROM emails WHERE message_id = 2003"
        ).fetchone()
        assert (row["subject"], row["emlx_path"]) == ("Kept", str(new_path))

    def test_sync_sorts_new_by_mtime(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        """With cap=1, the newer file should be indexed."""
        import os
        import time

        # Create older file first
        older = self._create_emlx(mail_dir, "acc1", "INBOX", 1001)
        time.sleep(0.05)
        # Create newer file
        self._create_emlx(mail_dir, "acc1", "INBOX", 1002)

        # Make sure mtime differs
        os.utime(older, (time.time() - 100, time.time() - 100))

        with patch(
            "apple_mail_mcp.index.sync.get_index_max_emails",
            return_value=1,
        ):
            result = sync_from_disk(sync_db, mail_dir)

        # Only 1 should be indexed (the newer one, msg 1002)
        assert result.added == 1
        cursor = sync_db.execute("SELECT message_id FROM emails")
        msg_id = cursor.fetchone()["message_id"]
        assert msg_id == 1002

    def test_sync_logs_cap_warning(
        self, sync_db: sqlite3.Connection, mail_dir: Path, caplog
    ):
        """Sync logs an aggregate cap warning when mailboxes hit limit."""
        import logging

        # Create more files than the cap
        for i in range(3):
            self._create_emlx(mail_dir, "acc1", "INBOX", 2000 + i)

        with (
            patch(
                "apple_mail_mcp.index.sync.get_index_max_emails",
                return_value=1,
            ),
            caplog.at_level(logging.WARNING),
        ):
            sync_from_disk(sync_db, mail_dir)

        assert "hit cap" in caplog.text


class TestSyncIsolatesHostileFiles:
    """One bad .emlx must not abort the reconcile or hold the lock (#125)."""

    PLIST = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<plist version="1.0"><dict>'
        b"<key>flags</key><integer>0</integer>"
        b"<key>date-received</key><real>1160347200</real>"
        b"</dict></plist>\n"
    )

    @pytest.fixture
    def sync_db(self, tmp_path: Path):
        db_path = tmp_path / "sync_test.db"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(get_schema_sql())
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
        yield conn
        conn.close()

    @pytest.fixture
    def mail_dir(self, tmp_path: Path) -> Path:
        mail_dir = tmp_path / "Mail" / "V10"
        mail_dir.mkdir(parents=True)
        return mail_dir

    def _write(self, mail_dir: Path, msg_id: int, headers: bytes) -> Path:
        mbox = mail_dir / "acc1" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True, exist_ok=True)
        msg = headers + b"Content-Type: text/plain; charset=us-ascii\n\nbody\n"
        path = mbox / f"{msg_id}.emlx"
        path.write_bytes(f"{len(msg)}\n".encode() + msg + self.PLIST)
        return path

    def _write_ok(self, mail_dir: Path, msg_id: int) -> Path:
        return self._write(
            mail_dir,
            msg_id,
            f"From: a@example.com\nSubject: {msg_id}\n".encode(),
        )

    def test_hostile_date_header_is_indexed_not_fatal(
        self, sync_db: sqlite3.Connection, mail_dir: Path
    ):
        self._write_ok(mail_dir, 1001)
        self._write(
            mail_dir,
            1002,
            b"From: a@example.com\nSubject: old\n"
            b"Date: Sun, 08 Oct 2006 23:34:16 \xef\xbf\xbd0100\n",
        )
        self._write(
            mail_dir,
            1003,
            b"From: =?utf-8?B?x?= <sender@example.com>\nSubject: spam\n",
        )

        result = sync_from_disk(sync_db, mail_dir)

        assert result.added == 3
        assert result.errors == 0
        assert not sync_db.in_transaction

    def test_unparseable_file_goes_to_dlq_and_sync_continues(
        self, sync_db: sqlite3.Connection, mail_dir: Path, monkeypatch
    ):
        from apple_mail_mcp.index import disk as disk_module

        self._write_ok(mail_dir, 1001)
        bad = self._write_ok(mail_dir, 1002)
        self._write_ok(mail_dir, 1003)

        real_parse = disk_module.parse_emlx

        def parse_or_explode(path: Path):
            if path == bad:
                # Not an EmlxParseError on purpose: whatever a future
                # parser throws must still be contained per file.
                raise AttributeError("'Header' object has no attribute 'split'")
            return real_parse(path)

        monkeypatch.setattr(disk_module, "parse_emlx", parse_or_explode)

        result = sync_from_disk(sync_db, mail_dir)

        assert result.added == 2
        assert result.errors == 1
        assert not sync_db.in_transaction
        rows = sync_db.execute(
            "SELECT emlx_path, error_type, error_message FROM failed_index_jobs"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["emlx_path"] == str(bad)
        assert rows[0]["error_type"] == "AttributeError"
        assert "split" in rows[0]["error_message"]
        # The other two files are in, and the sync is recorded as done.
        assert sync_db.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 2
        assert sync_db.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0]

    def test_dlq_names_the_real_cause_not_the_wrapper(
        self, sync_db: sqlite3.Connection, mail_dir: Path, monkeypatch
    ):
        bad = self._write_ok(mail_dir, 1002)

        def denied(_self):
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(Path, "read_bytes", denied)

        result = sync_from_disk(sync_db, mail_dir)

        assert result.added == 0
        assert result.errors == 1
        row = sync_db.execute(
            "SELECT emlx_path, error_type FROM failed_index_jobs"
        ).fetchone()
        assert row["emlx_path"] == str(bad)
        assert row["error_type"] == "PermissionError"

    def test_db_error_rolls_back_the_whole_reconcile(
        self, sync_db: sqlite3.Connection, mail_dir: Path, monkeypatch
    ):
        """A non-per-file failure propagates, but never leaves the
        connection inside its transaction (that held the write lock for
        the life of the process and turned into 'database is locked' for
        every other writer)."""
        from apple_mail_mcp.index import sync as sync_module

        self._write_ok(mail_dir, 1001)
        self._write_ok(mail_dir, 1002)

        real_row = sync_module.email_to_row
        calls = {"n": 0}

        def row_then_explode(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("database is locked")
            return real_row(*args, **kwargs)

        monkeypatch.setattr(sync_module, "email_to_row", row_then_explode)

        with pytest.raises(sqlite3.OperationalError):
            sync_from_disk(sync_db, mail_dir)

        assert not sync_db.in_transaction
        assert sync_db.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
        # The mailbox is known by name; nothing claims it was synced.
        known = sync_db.execute(
            "SELECT mailbox, last_sync, message_count FROM sync_state"
        ).fetchall()
        assert [tuple(row) for row in known] == [("INBOX", None, 0)]


class TestFolderGate:
    """A sync lists only the message directories whose modification
    time moved since the last one (#84)."""

    @pytest.fixture
    def sync_db(self, tmp_path: Path):
        conn = sqlite3.connect(tmp_path / "gate.db")
        conn.row_factory = sqlite3.Row
        conn.executescript(get_schema_sql())
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
        yield conn
        conn.close()

    @pytest.fixture
    def mail_dir(self, tmp_path: Path) -> Path:
        mail_dir = tmp_path / "Mail" / "V10"
        mail_dir.mkdir(parents=True)
        return mail_dir

    @pytest.fixture(autouse=True)
    def _no_cap(self):
        with patch(
            "apple_mail_mcp.index.sync.get_index_max_emails", return_value=None
        ):
            yield

    def _emlx(self, mail_dir: Path, mailbox: str, msg_id: int) -> Path:
        messages = mail_dir / "acc" / f"{mailbox}.mbox" / "Data" / "Messages"
        messages.mkdir(parents=True, exist_ok=True)
        path = messages / f"{msg_id}.emlx"
        path.write_bytes(b"100\nFrom: a@b.c\nSubject: Test\n\nBody text")
        return path

    def _settle(self, mail_dir: Path) -> None:
        """Age every directory past the window in which a sync will
        not yet record a modification time."""
        import os
        import time

        old = time.time() - 60
        for root, _dirs, _files in os.walk(mail_dir):
            os.utime(root, (old, old))

    def _sync(self, conn, mail_dir, **kwargs) -> tuple[SyncResult, list[str]]:
        """Run a sync; also return the Messages directories it listed."""
        from apple_mail_mcp.index import disk

        listed: list[str] = []
        real_scandir = disk.os.scandir

        def scandir(path):
            if str(path).endswith("Messages"):
                listed.append(Path(path).parts[-3])
            return real_scandir(path)

        with patch.object(disk.os, "scandir", scandir):
            result = sync_from_disk(conn, mail_dir, **kwargs)
        return result, sorted(listed)

    def _ids(self, conn) -> list[int]:
        rows = conn.execute("SELECT message_id FROM emails ORDER BY 1")
        return [r[0] for r in rows]

    def test_unchanged_directories_are_not_listed_again(
        self, sync_db, mail_dir
    ):
        self._emlx(mail_dir, "INBOX", 1)
        self._emlx(mail_dir, "Sent", 2)
        self._settle(mail_dir)

        first, listed = self._sync(sync_db, mail_dir)
        assert first.added == 2
        assert listed == ["INBOX.mbox", "Sent.mbox"]

        second, listed = self._sync(sync_db, mail_dir)
        assert second.total_changes == 0
        assert listed == []
        assert self._ids(sync_db) == [1, 2]

    def test_only_the_changed_directory_is_listed(self, sync_db, mail_dir):
        self._emlx(mail_dir, "INBOX", 1)
        gone = self._emlx(mail_dir, "Sent", 2)
        self._emlx(mail_dir, "Archive", 3)
        self._settle(mail_dir)
        self._sync(sync_db, mail_dir)

        self._emlx(mail_dir, "INBOX", 4)
        gone.unlink()
        result, listed = self._sync(sync_db, mail_dir)

        assert (result.added, result.deleted) == (1, 1)
        assert listed == ["INBOX.mbox", "Sent.mbox"]
        assert self._ids(sync_db) == [1, 3, 4]

    def test_removed_mailbox_loses_its_rows(self, sync_db, mail_dir):
        import shutil

        self._emlx(mail_dir, "INBOX", 1)
        self._emlx(mail_dir, "Old", 2)
        self._settle(mail_dir)
        self._sync(sync_db, mail_dir)

        shutil.rmtree(mail_dir / "acc" / "Old.mbox")
        result, _ = self._sync(sync_db, mail_dir)

        assert result.deleted == 1
        assert self._ids(sync_db) == [1]

    def test_rows_without_a_file_go_even_when_directories_are_unchanged(
        self, sync_db, mail_dir
    ):
        """Rows outside every unchanged directory are still compared:
        one with no path, one whose path sorts before the store and one
        after it."""
        self._emlx(mail_dir, "INBOX", 1)
        self._emlx(mail_dir, "Sent", 2)
        self._settle(mail_dir)
        self._sync(sync_db, mail_dir)
        for msg_id, path in [(7, None), (8, "/a/gone.emlx"), (9, "~/z.emlx")]:
            sync_db.execute(
                "INSERT INTO emails (message_id, account, mailbox, emlx_path) "
                "VALUES (?, 'acc', 'Ghost', ?)",
                (msg_id, path),
            )
        sync_db.commit()

        result, listed = self._sync(sync_db, mail_dir)

        assert listed == []
        assert result.deleted == 3
        assert self._ids(sync_db) == [1, 2]

    def test_directory_is_listed_again_when_the_index_lost_a_row(
        self, sync_db, mail_dir
    ):
        """The recorded time vouches for the directory, not for the
        index: a row gone from the index must come back."""
        self._emlx(mail_dir, "INBOX", 1)
        self._emlx(mail_dir, "INBOX", 2)
        self._settle(mail_dir)
        self._sync(sync_db, mail_dir)
        sync_db.execute("DELETE FROM emails WHERE message_id = 2")
        sync_db.commit()

        result, listed = self._sync(sync_db, mail_dir)

        assert result.added == 1
        assert listed == ["INBOX.mbox"]
        assert self._ids(sync_db) == [1, 2]

    def test_recently_changed_directory_is_not_trusted_yet(
        self, sync_db, mail_dir
    ):
        """A file added in the same instant as the walk could be missed
        if the time were recorded at once."""
        self._emlx(mail_dir, "INBOX", 1)

        self._sync(sync_db, mail_dir)
        _, listed = self._sync(sync_db, mail_dir)

        assert listed == ["INBOX.mbox"]

    def test_full_lists_everything(self, sync_db, mail_dir):
        self._emlx(mail_dir, "INBOX", 1)
        self._settle(mail_dir)
        self._sync(sync_db, mail_dir)

        _, listed = self._sync(sync_db, mail_dir, full=True)

        assert listed == ["INBOX.mbox"]

    def test_unindexable_file_is_retried_by_a_full_sync_only(
        self, sync_db, mail_dir
    ):
        self._emlx(mail_dir, "INBOX", 1)
        bad = self._emlx(mail_dir, "INBOX", 2)
        bad.write_bytes(b"not an emlx file")
        self._settle(mail_dir)
        first, _ = self._sync(sync_db, mail_dir)
        assert self._ids(sync_db) == [1]
        tried = first.added + first.errors

        again, listed = self._sync(sync_db, mail_dir)
        assert listed == []
        assert again.added + again.errors == 0

        retried, _ = self._sync(sync_db, mail_dir, full=True)
        assert retried.added + retried.errors <= tried
        assert self._ids(sync_db) == [1]

    def test_changed_cap_lists_everything(self, sync_db, mail_dir):
        for msg_id in (1, 2, 3):
            self._emlx(mail_dir, "INBOX", msg_id)
        self._settle(mail_dir)
        with patch(
            "apple_mail_mcp.index.sync.get_index_max_emails", return_value=2
        ):
            self._sync(sync_db, mail_dir)
            assert len(self._ids(sync_db)) == 2
            _, listed = self._sync(sync_db, mail_dir)
            assert listed == []

        result, listed = self._sync(sync_db, mail_dir)

        assert listed == ["INBOX.mbox"]
        assert result.added == 1
        assert self._ids(sync_db) == [1, 2, 3]

    def test_newly_excluded_account_loses_its_rows(self, sync_db, mail_dir):
        self._emlx(mail_dir, "INBOX", 1)
        self._settle(mail_dir)
        self._sync(sync_db, mail_dir)

        result, listed = self._sync(
            sync_db, mail_dir, exclude_account_uuids={"acc"}
        )

        assert listed == []
        assert result.deleted == 1
        assert self._ids(sync_db) == []

    def test_directory_holding_subdirectories_is_always_listed(
        self, sync_db, mail_dir
    ):
        """Its own time says nothing about what lies below it."""
        self._emlx(mail_dir, "INBOX", 1)
        messages = mail_dir / "acc" / "INBOX.mbox" / "Data" / "Messages"
        nested = messages / "Messages"
        nested.mkdir()
        (nested / "2.emlx").write_bytes(
            b"100\nFrom: a@b.c\nSubject: Test\n\nBody text"
        )
        self._settle(mail_dir)
        self._sync(sync_db, mail_dir)
        assert self._ids(sync_db) == [1, 2]

        (nested / "2.emlx").unlink()
        import os
        import time

        old = time.time() - 30
        os.utime(nested, (old, old))
        result, _ = self._sync(sync_db, mail_dir)

        assert result.deleted == 1
        assert self._ids(sync_db) == [1]

    def test_upgrade_drops_the_record(self, tmp_path):
        from apple_mail_mcp.index.schema import init_database

        path = tmp_path / "v5.db"
        conn = init_database(path)
        conn.execute("UPDATE schema_version SET version = 5")
        conn.execute(
            "INSERT INTO disk_dirs (path, mtime_ns, indexed) "
            "VALUES ('/x/Messages', 1, 3)"
        )
        conn.commit()
        conn.close()

        conn = init_database(path)
        assert conn.execute("SELECT COUNT(*) FROM disk_dirs").fetchone()[0] == 0
        conn.close()


class TestWalkMessageDirs:
    def test_finds_the_same_files_as_the_flat_inventory(self, tmp_path):
        from apple_mail_mcp.index.disk import (
            _infer_account_mailbox,
            extract_message_id,
            scan_emlx_files,
            walk_message_dirs,
        )

        def flat_inventory(mail_dir, accounts):
            """The inventory by the plain recursive file search."""
            for path in scan_emlx_files(
                mail_dir, exclude_account_uuids=accounts
            ):
                try:
                    msg_id = extract_message_id(path)
                except ValueError:
                    continue
                account, mailbox = _infer_account_mailbox(path, mail_dir)
                yield (account, mailbox, msg_id, str(path))

        mail_dir = tmp_path / "V10"
        layout = [
            "acc1/INBOX.mbox/Data/Messages/1.emlx",
            "acc1/INBOX.mbox/Data/Messages/2.partial.emlx",
            "acc1/INBOX.mbox/Junk.mbox/STORE/Data/1/2/Messages/3.emlx",
            "acc1/[Gmail].mbox/All Mail.mbox/Data/Messages/4.emlx",
            "acc1/[Gmail].mbox/Drafts.mbox/Data/Messages/5.emlx",
            "acc1/Drafts.mbox/Data/Messages/6.emlx",
            "acc2/Work/Projects.mbox/Data/Messages/7.emlx",
            "acc2/INBOX.mbox/Data/Messages/notes.emlx",
            "acc2/INBOX.mbox/Data/Messages/8.txt",
            "hidden/INBOX.mbox/Data/Messages/9.emlx",
        ]
        for rel in layout:
            path = mail_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")

        for accounts in (None, {"hidden"}):
            flat = sorted(flat_inventory(mail_dir, accounts))
            walked = sorted(
                entry
                for message_dir in walk_message_dirs(
                    mail_dir, exclude_account_uuids=accounts
                )
                for entry in message_dir.entries or []
            )
            assert walked == flat
            assert len(flat) == (5 if accounts else 6)

    def test_missing_store_yields_nothing(self, tmp_path):
        from apple_mail_mcp.index.disk import walk_message_dirs

        assert list(walk_message_dirs(tmp_path / "absent")) == []


class TestSkippedFilesAreRecorded:
    """A file the parser passes over without an error — too large, or
    not a message file — is recorded with its reason, where it used to
    leave no trace."""

    @pytest.fixture
    def sync_db(self, tmp_path: Path):
        conn = sqlite3.connect(tmp_path / "skip.db")
        conn.row_factory = sqlite3.Row
        conn.executescript(get_schema_sql())
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
        yield conn
        conn.close()

    def _messages(self, tmp_path: Path) -> tuple[Path, Path]:
        mail_dir = tmp_path / "Mail" / "V10"
        messages = mail_dir / "acc" / "INBOX.mbox" / "Data" / "Messages"
        messages.mkdir(parents=True)
        return mail_dir, messages

    def _recorded(self, conn) -> dict[str, tuple[str, str]]:
        rows = conn.execute(
            "SELECT emlx_path, error_type, error_message "
            "FROM failed_index_jobs"
        )
        return {Path(r[0]).name: (r[1], r[2]) for r in rows}

    def test_file_without_a_byte_count(self, sync_db, tmp_path):
        mail_dir, messages = self._messages(tmp_path)
        (messages / "1.emlx").write_bytes(b"100\nSubject: Fine\n\nBody")
        (messages / "2.emlx").write_bytes(b"this is not a message\n")
        (messages / "3.emlx").write_bytes(b"")

        result = sync_from_disk(sync_db, mail_dir)

        assert (result.added, result.skipped, result.errors) == (1, 2, 0)
        recorded = self._recorded(sync_db)
        assert set(recorded) == {"2.emlx", "3.emlx"}
        kind, reason = recorded["2.emlx"]
        assert kind == "EmlxSkipped"
        assert "not a message file" in reason

    def test_file_over_the_size_limit(self, sync_db, tmp_path):
        from apple_mail_mcp.index import disk

        mail_dir, messages = self._messages(tmp_path)
        (messages / "1.emlx").write_bytes(
            b"100\nSubject: Big\n\n" + b"x" * 4096
        )

        with patch.object(disk, "MAX_EMLX_SIZE", 1024):
            result = sync_from_disk(sync_db, mail_dir)

        assert (result.added, result.skipped) == (0, 1)
        kind, reason = self._recorded(sync_db)["1.emlx"]
        assert kind == "EmlxSkipped"
        assert reason.startswith("larger than")

    def test_record_clears_once_the_file_is_indexed(self, sync_db, tmp_path):
        mail_dir, messages = self._messages(tmp_path)
        path = messages / "1.emlx"
        path.write_bytes(b"still being written")
        sync_from_disk(sync_db, mail_dir)
        assert set(self._recorded(sync_db)) == {"1.emlx"}

        path.write_bytes(b"100\nSubject: Done\n\nBody")
        result = sync_from_disk(sync_db, mail_dir, full=True)

        assert result.added == 1
        assert self._recorded(sync_db) == {}

    def test_status_counts_skipped_apart_from_failed(self, tmp_path):
        from apple_mail_mcp.index.manager import IndexManager

        manager = IndexManager(db_path=tmp_path / "stats.db")
        conn = manager._get_conn()
        for path, kind in [
            ("/a/1.emlx", "EmlxSkipped"),
            ("/a/2.emlx", "EmlxSkipped"),
            ("/a/3.emlx", "HeaderParseError"),
        ]:
            conn.execute(
                "INSERT INTO failed_index_jobs "
                "(emlx_path, account, mailbox, error_type, error_message) "
                "VALUES (?, 'acc', 'INBOX', ?, 'm')",
                (path, kind),
            )
        conn.commit()

        with patch(
            "apple_mail_mcp.index.disk.find_mail_directory",
            side_effect=PermissionError("no access"),
        ):
            stats = manager.get_stats()

        assert stats.skipped_files_count == 2
        assert stats.failed_jobs_count == 1
        manager.close()
        IndexManager._instance = None
