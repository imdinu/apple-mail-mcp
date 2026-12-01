"""Tests for IndexManager class.

Tests the central orchestration class for the FTS5 search index:
- Singleton pattern
- Index existence checking
- Sync operations
- Staleness detection
- Search delegation
- Statistics
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from apple_mail_mcp.index.manager import IndexManager, IndexStats
from apple_mail_mcp.index.schema import INSERT_EMAIL_SQL, email_to_row


class TestIndexManagerSingleton:
    """Tests for singleton pattern."""

    def teardown_method(self):
        """Reset singleton after each test."""
        IndexManager._instance = None

    def test_get_instance_returns_same_object(self):
        """get_instance returns the same IndexManager object."""
        m1 = IndexManager.get_instance()
        m2 = IndexManager.get_instance()
        assert m1 is m2

    def test_reset_clears_singleton(self):
        """Resetting _instance creates new manager."""
        m1 = IndexManager.get_instance()
        IndexManager._instance = None
        m2 = IndexManager.get_instance()
        assert m1 is not m2

    def test_custom_db_path_is_used(self, tmp_path):
        """Custom db_path is used when provided."""
        custom_path = tmp_path / "custom.db"
        manager = IndexManager(db_path=custom_path)
        assert manager.db_path == custom_path


class TestHasIndex:
    """Tests for index existence checking."""

    def teardown_method(self):
        IndexManager._instance = None

    @pytest.mark.parametrize(
        "file_exists, expected", [(False, False), (True, True)]
    )
    def test_has_index_reflects_db_existence(
        self, tmp_path, file_exists, expected
    ):
        """has_index returns True iff the database file exists."""
        db_path = tmp_path / "test.db"
        if file_exists:
            db_path.touch()
        manager = IndexManager(db_path=db_path)
        assert manager.has_index() is expected


class TestGetStats:
    """Tests for index statistics."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_get_stats_returns_index_stats(self, temp_db_path):
        """get_stats returns IndexStats dataclass."""
        manager = IndexManager(db_path=temp_db_path)

        # Initialize the database by getting connection
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject) "
            "VALUES (1, 'test', 'INBOX', 'Test')"
        )
        conn.commit()

        stats = manager.get_stats()

        assert isinstance(stats, IndexStats)
        assert stats.email_count == 1
        assert stats.mailbox_count == 1

    def test_get_stats_reports_zero_for_empty_index(self, temp_db_path):
        """get_stats reports zero counts for empty index."""
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()  # Initialize DB

        stats = manager.get_stats()

        assert stats.email_count == 0
        assert stats.mailbox_count == 0
        assert stats.last_sync is None

    def test_get_stats_calculates_staleness(self, temp_db_path):
        """get_stats calculates staleness hours from last_sync."""
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Set a sync time 2 hours ago
        two_hours_ago = (datetime.now() - timedelta(hours=2)).isoformat()
        conn.execute(
            "INSERT INTO sync_state (account, mailbox, last_sync) "
            "VALUES ('test', 'INBOX', ?)",
            (two_hours_ago,),
        )
        conn.commit()

        stats = manager.get_stats()

        assert stats.staleness_hours is not None
        assert 1.9 < stats.staleness_hours < 2.1  # Allow small timing variance


class TestIsStale:
    """Tests for staleness detection."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_is_stale_returns_true_when_never_synced(self, temp_db_path):
        """is_stale returns True when no sync has occurred."""
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()  # Initialize DB

        assert manager.is_stale() is True

    def test_is_stale_returns_true_when_old(self, temp_db_path):
        """is_stale returns True when last sync exceeds threshold."""
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Set sync time beyond default staleness threshold (24h)
        old_time = (datetime.now() - timedelta(hours=25)).isoformat()
        conn.execute(
            "INSERT INTO sync_state (account, mailbox, last_sync) "
            "VALUES ('test', 'INBOX', ?)",
            (old_time,),
        )
        conn.commit()

        assert manager.is_stale() is True

    def test_is_stale_returns_false_when_recent(self, temp_db_path):
        """is_stale returns False when last sync is recent."""
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Set recent sync time
        recent_time = datetime.now().isoformat()
        conn.execute(
            "INSERT INTO sync_state (account, mailbox, last_sync) "
            "VALUES ('test', 'INBOX', ?)",
            (recent_time,),
        )
        conn.commit()

        assert manager.is_stale() is False


class TestSyncUpdates:
    """Tests for disk-based sync."""

    def teardown_method(self):
        IndexManager._instance = None

    @patch("apple_mail_mcp.index.sync.sync_from_disk")
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_updates_calls_disk_sync(
        self, mock_find, mock_sync, temp_db_path
    ):
        """sync_updates calls sync_from_disk with correct args."""
        mock_find.return_value = Path("/fake/mail")
        mock_result = MagicMock()
        mock_result.total_changes = 5
        mock_sync.return_value = mock_result

        manager = IndexManager(db_path=temp_db_path)
        result = manager.sync_updates()

        assert result == 5
        mock_sync.assert_called_once()

    @patch("apple_mail_mcp.index.sync.sync_from_disk")
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_updates_repairs_fts_left_by_replace(
        self, mock_find, mock_sync, temp_db_path
    ):
        """An index written before recursive_triggers heals on sync."""
        mock_find.return_value = Path("/fake/mail")
        mock_sync.return_value = MagicMock(total_changes=0)
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute("PRAGMA recursive_triggers=OFF")
        for content in ("oldword123", "newword456"):
            email = {"id": 1, "subject": "S", "content": content}
            row = email_to_row(email, "acc", "INBOX")
            conn.execute(INSERT_EMAIL_SQL, row)
        conn.commit()
        conn.execute("PRAGMA recursive_triggers=ON")
        count = "SELECT COUNT(*) FROM emails_fts_docsize"
        assert conn.execute(count).fetchone()[0] == 2

        manager.sync_updates()

        assert conn.execute(count).fetchone()[0] == 1
        manager.close()

    @patch("apple_mail_mcp.index.manager.repair_fts_index")
    @patch("apple_mail_mcp.index.sync.sync_from_disk")
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_updates_survives_failed_fts_repair(
        self, mock_find, mock_sync, mock_repair, temp_db_path
    ):
        """The reconcile already committed; a failed repair is not fatal."""
        import sqlite3

        mock_find.return_value = Path("/fake/mail")
        mock_sync.return_value = MagicMock(total_changes=4)
        mock_repair.side_effect = sqlite3.OperationalError("database is locked")

        manager = IndexManager(db_path=temp_db_path)
        assert manager.sync_updates() == 4
        manager.close()

    @pytest.mark.parametrize("error_cls", [FileNotFoundError, PermissionError])
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_updates_handles_inaccessible_mail_dir(
        self, mock_find, error_cls, temp_db_path
    ):
        """sync_updates returns 0 when mail directory is inaccessible."""
        mock_find.side_effect = error_cls("Cannot access")

        manager = IndexManager(db_path=temp_db_path)
        assert manager.sync_updates() == 0


class TestSearch:
    """Tests for search delegation."""

    def teardown_method(self):
        IndexManager._instance = None

    @patch("apple_mail_mcp.index.search.search_fts")
    def test_search_delegates_to_search_fts(self, mock_search, temp_db_path):
        """search delegates to search_fts function."""
        mock_search.return_value = []

        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()  # Initialize connection

        manager.search("invoice", account="Work", mailbox="INBOX", limit=10)

        mock_search.assert_called_once()
        call_args = mock_search.call_args
        assert call_args[0][1] == "invoice"  # query
        assert call_args[1]["account"] == "Work"
        assert call_args[1]["mailbox"] == "INBOX"
        assert call_args[1]["limit"] == 10


class TestClose:
    """Tests for connection management."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_close_is_idempotent(self, temp_db_path):
        """close() closes the connection and can be called repeatedly."""
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()

        manager.close()
        assert manager._conn is None

        manager.close()  # Should not raise
        assert manager._conn is None


class TestGetIndexedMessageIds:
    """Tests for get_indexed_message_ids."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_returns_empty_set_when_no_emails(self, temp_db_path):
        """get_indexed_message_ids returns empty set for empty index."""
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()

        ids = manager.get_indexed_message_ids()

        assert ids == set()

    def test_returns_all_message_ids(self, temp_db_path):
        """get_indexed_message_ids returns all IDs when no filter."""
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Insert test emails
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'a', 'm1'), (2, 'a', 'm1'), (3, 'b', 'm2')"
        )
        conn.commit()

        ids = manager.get_indexed_message_ids()

        assert ids == {1, 2, 3}

    def test_filters_by_account(self, temp_db_path):
        """get_indexed_message_ids filters by account."""
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'a', 'm1'), (2, 'a', 'm1'), (3, 'b', 'm2')"
        )
        conn.commit()

        ids = manager.get_indexed_message_ids(account="a")

        assert ids == {1, 2}

    def test_filters_by_account_and_mailbox(self, temp_db_path):
        """get_indexed_message_ids filters by both account and mailbox."""
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'a', 'm1'), (2, 'a', 'm2'), (3, 'b', 'm1')"
        )
        conn.commit()

        ids = manager.get_indexed_message_ids(account="a", mailbox="m1")

        assert ids == {1}


class TestFindEmailLocation:
    """Tests for find_email_location (#37)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_found(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-1', 'INBOX')"
        )
        conn.commit()

        result = manager.find_email_location(42)
        assert result == ("uuid-1", "INBOX")

    def test_not_found(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()

        assert manager.find_email_location(999) is None

    def test_with_filters(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-1', 'INBOX')"
        )
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-2', 'Sent')"
        )
        conn.commit()

        result = manager.find_email_location(
            42, account="uuid-2", mailbox="Sent"
        )
        assert result == ("uuid-2", "Sent")


class TestFindEmailPath:
    """Tests for find_email_path (#37)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_found(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, emlx_path) "
            "VALUES (42, 'uuid-1', 'INBOX', '/path/to/42.emlx')"
        )
        conn.commit()

        result = manager.find_email_path(42)
        assert result is not None
        assert str(result) == "/path/to/42.emlx"

    def test_null_path(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-1', 'INBOX')"
        )
        conn.commit()

        assert manager.find_email_path(42) is None


class TestDeleteEmail:
    """Tests for delete_email (#74)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_deletes_matching_row(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, content) "
            "VALUES (42, 'uuid-1', 'INBOX', 'Hello', 'a@b.com', 'body')"
        )
        conn.commit()

        deleted = manager.delete_email(42)

        assert deleted == 1
        assert manager.find_email_path(42) is None
        # FTS5 row should be gone too via the AFTER DELETE trigger
        fts_count = conn.execute(
            "SELECT COUNT(*) AS n FROM emails_fts WHERE subject MATCH 'Hello'"
        ).fetchone()["n"]
        assert fts_count == 0

    def test_returns_zero_when_no_match(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        assert manager.delete_email(999) == 0

    def test_scopes_by_account_and_mailbox(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-A', 'INBOX')"
        )
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (42, 'uuid-B', 'INBOX')"
        )
        conn.commit()

        deleted = manager.delete_email(42, account="uuid-A", mailbox="INBOX")

        assert deleted == 1
        # The uuid-B row survives
        remaining = conn.execute(
            "SELECT account FROM emails WHERE message_id = 42"
        ).fetchall()
        assert len(remaining) == 1
        assert remaining[0]["account"] == "uuid-B"


class TestBuildFromDiskTriggers:
    """Verify FTS5 triggers are reactivated after build_from_disk.

    Regression for the watcher race: if triggers were recreated AFTER
    rebuild_fts_index (the old order), any INSERT that landed between
    rebuild and recreation would never enter emails_fts. The reorder
    in build_from_disk fixes that — this test verifies the invariant
    that any INSERT after build_from_disk fires the trigger.
    """

    def teardown_method(self):
        IndexManager._instance = None

    def test_after_insert_trigger_active_post_build(
        self, tmp_path, temp_db_path, monkeypatch
    ):
        manager = IndexManager(db_path=temp_db_path)

        # Empty mail dir — build_from_disk traverses nothing.
        empty_mail = tmp_path / "Mail" / "V10"
        empty_mail.mkdir(parents=True)
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: empty_mail,
        )
        manager.build_from_disk()

        conn = manager._get_conn()

        # Post-build INSERT should fire the AFTER INSERT trigger and
        # land in emails_fts.
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, content) "
            "VALUES (1, 'acc', 'INBOX', 'Hello world', 's@x.com', 'Body')"
        )
        conn.commit()

        match_count = conn.execute(
            "SELECT COUNT(*) AS n FROM emails_fts "
            "WHERE emails_fts MATCH 'Hello'"
        ).fetchone()["n"]
        assert match_count == 1, (
            "AFTER INSERT trigger missing — emails_fts not populated. "
            "Likely the trigger recreation order regressed."
        )

    def test_after_delete_trigger_active_post_build(
        self, tmp_path, temp_db_path, monkeypatch
    ):
        manager = IndexManager(db_path=temp_db_path)

        empty_mail = tmp_path / "Mail" / "V10"
        empty_mail.mkdir(parents=True)
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: empty_mail,
        )
        manager.build_from_disk()

        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, content) "
            "VALUES (2, 'acc', 'INBOX', 'Goodbye', 's@x.com', 'Body')"
        )
        conn.execute("DELETE FROM emails WHERE message_id = 2")
        conn.commit()

        match_count = conn.execute(
            "SELECT COUNT(*) AS n FROM emails_fts "
            "WHERE emails_fts MATCH 'Goodbye'"
        ).fetchone()["n"]
        assert match_count == 0, (
            "AFTER DELETE trigger missing — emails_fts retained a deleted row."
        )

    def test_triggers_present_when_rebuild_fts_runs(
        self, tmp_path, temp_db_path, monkeypatch
    ):
        """Order regression: triggers must be recreated BEFORE
        rebuild_fts_index runs. If the order is reversed, any
        concurrent INSERT during the rebuild window lands in `emails`
        but never reaches `emails_fts`.
        """
        manager = IndexManager(db_path=temp_db_path)

        # Fake mail dir with one valid .emlx so total_indexed > 0
        # and rebuild_fts_index actually runs.
        mail_dir = tmp_path / "Mail" / "V10"
        mbox = mail_dir / "acc1" / "INBOX.mbox" / "Data" / "Messages"
        mbox.mkdir(parents=True)
        emlx = mbox / "1001.emlx"
        emlx.write_bytes(b"100\nFrom: t@t.com\nSubject: Test\n\nBody")

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: mail_dir,
        )

        triggers_at_rebuild_time: list[str] = []

        def hook_rebuild(conn):
            rows = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='trigger' "
                "AND name IN ('emails_ai', 'emails_ad', 'emails_au')"
            ).fetchall()
            triggers_at_rebuild_time.extend(r[0] for r in rows)
            # Skip the actual rebuild — we only want to inspect state.

        monkeypatch.setattr(
            "apple_mail_mcp.index.manager.rebuild_fts_index",
            hook_rebuild,
        )

        manager.build_from_disk()

        assert "emails_ai" in triggers_at_rebuild_time, (
            "AFTER INSERT trigger missing when rebuild_fts_index ran "
            "— trigger recreation order regressed."
        )
        assert "emails_ad" in triggers_at_rebuild_time
        assert "emails_au" in triggers_at_rebuild_time


class TestParseFailureDLQ:
    """Tests for record_parse_failure / clear_parse_failure (#58)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_record_inserts_new_failure(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)

        manager.record_parse_failure(
            "/Library/Mail/V10/uuid/INBOX/Messages/42.emlx",
            "uuid-1",
            "INBOX",
            ValueError("malformed plist"),
        )

        conn = manager._get_conn()
        row = conn.execute(
            "SELECT account, mailbox, error_type, error_message, "
            "attempt_count FROM failed_index_jobs"
        ).fetchone()
        assert row["account"] == "uuid-1"
        assert row["mailbox"] == "INBOX"
        assert row["error_type"] == "ValueError"
        assert row["error_message"] == "malformed plist"
        assert row["attempt_count"] == 1

    def test_record_idempotent_increments_attempt_count(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        path = "/path/42.emlx"

        manager.record_parse_failure(
            path, "uuid-1", "INBOX", ValueError("first")
        )
        manager.record_parse_failure(path, "uuid-1", "INBOX", OSError("second"))
        manager.record_parse_failure(path, "uuid-1", "INBOX", OSError("third"))

        conn = manager._get_conn()
        row = conn.execute(
            "SELECT attempt_count, error_type, error_message, "
            "first_seen, last_seen FROM failed_index_jobs"
        ).fetchone()
        assert row["attempt_count"] == 3
        # Latest error wins on type/message; first_seen survives
        assert row["error_type"] == "OSError"
        assert row["error_message"] == "third"

    def test_record_truncates_long_messages(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        long_msg = "x" * 1000

        manager.record_parse_failure(
            "/path/42.emlx",
            "uuid-1",
            "INBOX",
            ValueError(long_msg),
        )

        conn = manager._get_conn()
        stored = conn.execute(
            "SELECT error_message FROM failed_index_jobs"
        ).fetchone()["error_message"]
        assert len(stored) == 500

    def test_clear_removes_entry(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        path = "/path/42.emlx"
        manager.record_parse_failure(
            path, "uuid-1", "INBOX", ValueError("oops")
        )

        deleted = manager.clear_parse_failure(path)

        assert deleted == 1
        conn = manager._get_conn()
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM failed_index_jobs"
        ).fetchone()["n"]
        assert count == 0

    def test_clear_returns_zero_when_absent(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        assert manager.clear_parse_failure("/never/seen.emlx") == 0

    def test_get_stats_includes_failed_jobs_count(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager.record_parse_failure("/a.emlx", "u", "INBOX", ValueError("a"))
        manager.record_parse_failure("/b.emlx", "u", "INBOX", ValueError("b"))

        stats = manager.get_stats()
        assert stats.failed_jobs_count == 2


class TestSearchAttachments:
    """Tests for search_attachments (#37)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_basic(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, "
            "date_received, attachment_count) "
            "VALUES (1, 'acc', 'INBOX', 'Test', 'a@b.com', "
            "'2024-01-01', 1)"
        )
        rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO attachments "
            "(email_rowid, filename, mime_type, file_size) "
            "VALUES (?, 'invoice.pdf', 'application/pdf', 100)",
            (rowid,),
        )
        conn.commit()

        results = manager.search_attachments("invoice")
        assert len(results) == 1
        assert results[0]["filename"] == "invoice.pdf"

    def test_with_filters(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, "
            "date_received, attachment_count) "
            "VALUES (1, 'acc1', 'INBOX', 'Test', 'a@b.com', "
            "'2024-01-01', 1)"
        )
        rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO attachments "
            "(email_rowid, filename) VALUES (?, 'doc.pdf')",
            (rowid,),
        )
        conn.commit()

        # Should find with matching account
        results = manager.search_attachments("doc", account="acc1")
        assert len(results) == 1

        # Should not find with wrong account
        results = manager.search_attachments("doc", account="other")
        assert len(results) == 0


class TestGetEmailAttachments:
    """Tests for get_email_attachments (#36)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_found(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject) "
            "VALUES (42, 'acc', 'INBOX', 'Test')"
        )
        rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO attachments "
            "(email_rowid, filename, mime_type, file_size, content_id) "
            "VALUES (?, 'doc.pdf', 'application/pdf', 500, NULL)",
            (rowid,),
        )
        conn.commit()

        result = manager.get_email_attachments(42)
        assert result is not None
        assert len(result) == 1
        assert result[0]["filename"] == "doc.pdf"
        assert result[0]["size"] == 500

    def test_not_found(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager._get_conn()

        assert manager.get_email_attachments(999) is None


class TestGetStatsWithCapped:
    """Tests for capped_mailboxes in IndexStats (#17)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_get_stats_includes_capped_mailboxes(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()

        # Insert emails to hit the cap (default 5000)
        # Use a smaller cap via env override
        for i in range(3):
            conn.execute(
                "INSERT INTO emails (message_id, account, mailbox) "
                f"VALUES ({i}, 'acc', 'INBOX')"
            )
        conn.commit()

        with patch(
            "apple_mail_mcp.index.manager.get_index_max_emails",
            return_value=3,
        ):
            stats = manager.get_stats()

        assert stats.capped_mailboxes == 1

    def test_no_capped_mailboxes(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'acc', 'INBOX')"
        )
        conn.commit()

        stats = manager.get_stats()
        assert stats.capped_mailboxes == 0


class TestDiskCountCache:
    """Tests for the get_stats() disk inventory TTL cache (#78)."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_disk_count_cached_across_calls(self, temp_db_path, monkeypatch):
        manager = IndexManager(db_path=temp_db_path)

        call_count = {"n": 0}

        def fake_inventory(mail_dir, exclude_account_uuids=None):
            call_count["n"] += 1
            return {("acc", "INBOX", i): "/p" for i in range(7)}

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.get_disk_inventory",
            fake_inventory,
        )

        # First call walks; second call returns cached value.
        s1 = manager.get_stats()
        s2 = manager.get_stats()
        assert s1.disk_email_count == 7
        assert s2.disk_email_count == 7
        assert call_count["n"] == 1, "second get_stats should hit cache"

    def test_disk_count_cache_expires(self, temp_db_path, monkeypatch):
        manager = IndexManager(db_path=temp_db_path)
        manager._DISK_COUNT_TTL_SEC = 0.05

        call_count = {"n": 0}

        def fake_inventory(mail_dir, exclude_account_uuids=None):
            call_count["n"] += 1
            return {("acc", "INBOX", i): "/p" for i in range(3)}

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.get_disk_inventory",
            fake_inventory,
        )

        manager.get_stats()
        assert call_count["n"] == 1
        time.sleep(0.06)
        manager.get_stats()
        assert call_count["n"] == 2, "cache should re-fetch after TTL expiry"

    def test_disk_count_failure_not_cached(self, temp_db_path, monkeypatch):
        # Permission errors must not be cached — the next call should
        # retry in case Full Disk Access has since been granted.
        manager = IndexManager(db_path=temp_db_path)

        call_count = {"n": 0}

        def boom(_, exclude_account_uuids=None):
            call_count["n"] += 1
            raise PermissionError("no FDA")

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.get_disk_inventory",
            boom,
        )

        s1 = manager.get_stats()
        s2 = manager.get_stats()
        assert s1.disk_email_count is None
        assert s2.disk_email_count is None
        assert call_count["n"] == 2, "failures must not be cached"

    def test_invalidate_disk_count_cache(self, temp_db_path, monkeypatch):
        manager = IndexManager(db_path=temp_db_path)

        call_count = {"n": 0}

        def fake_inventory(_, exclude_account_uuids=None):
            call_count["n"] += 1
            return {("acc", "INBOX", i): "/p" for i in range(5)}

        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.find_mail_directory",
            lambda: "/fake",
        )
        monkeypatch.setattr(
            "apple_mail_mcp.index.disk.get_disk_inventory",
            fake_inventory,
        )

        manager.get_stats()
        manager.invalidate_disk_count_cache()
        manager.get_stats()
        assert call_count["n"] == 2, "invalidate should force a re-walk"


class TestWatcher:
    """Tests for file watcher integration."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_watcher_not_running_initially_and_stop_is_safe(self, temp_db_path):
        """Watcher is not running initially; stop_watcher is a no-op."""
        manager = IndexManager(db_path=temp_db_path)
        assert manager.watcher_running is False
        manager.stop_watcher()  # Should not raise
        assert manager.watcher_running is False


class TestIndexWriterGate:
    """index_writer=False (#106): this process lost the writer lock.

    Orchestrated writers refuse loudly; opportunistic writes (reachable
    from read paths like get_email's stale-entry cleanup) no-op so the
    winning process's sync/watcher reconciles instead.
    """

    def teardown_method(self):
        IndexManager._instance = None

    def test_defaults_to_writer(self, temp_db_path):
        assert IndexManager(db_path=temp_db_path).index_writer is True

    @pytest.mark.parametrize(
        "method,args",
        [
            ("sync_updates", ()),
            ("build_from_disk", ()),
            ("rebuild", ()),
            ("start_watcher", ()),
        ],
    )
    def test_orchestrated_writers_raise_when_passive(
        self, temp_db_path, method, args
    ):
        manager = IndexManager(db_path=temp_db_path)
        manager.index_writer = False
        with pytest.raises(RuntimeError, match="index-passive"):
            getattr(manager, method)(*args)

    def test_delete_email_noops_when_passive(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager.index_writer = False
        assert manager.delete_email(12345) == 0
        # The gate short-circuits before a connection is opened.
        assert not temp_db_path.exists()

    def test_record_parse_failure_noops_when_passive(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager.index_writer = False
        manager.record_parse_failure(
            "/tmp/x.emlx", "acc", "INBOX", ValueError("boom")
        )
        assert not temp_db_path.exists()

    def test_clear_parse_failure_noops_when_passive(self, temp_db_path):
        manager = IndexManager(db_path=temp_db_path)
        manager.index_writer = False
        assert manager.clear_parse_failure("/tmp/x.emlx") == 0
        assert not temp_db_path.exists()


class TestIsEmpty:
    """Tests for distinguishing an empty index from a populated one."""

    def teardown_method(self):
        IndexManager._instance = None

    def test_fresh_index_is_empty(self, temp_db_path):
        """A database created but never filled holds no emails."""
        manager = IndexManager(db_path=temp_db_path)
        assert manager.is_empty() is True

    def test_index_with_rows_is_not_empty(self, temp_db_path):
        """One indexed email is enough to answer queries."""
        from apple_mail_mcp.index.schema import INSERT_EMAIL_SQL

        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        conn.execute(
            INSERT_EMAIL_SQL,
            (
                1001,
                "acct-uuid",
                "INBOX",
                "Quarterly report",
                "boss@company.com",
                "Body text",
                "2026-01-15T10:30:00",
                None,
                0,
            ),
        )
        conn.commit()

        assert manager.is_empty() is False


class TestSyncBlockedReason:
    """A blocked sync returns 0 changes — the same as a clean one.

    Without a recorded reason the caller reports "index up to date"
    while the index quietly goes stale (#110).
    """

    def teardown_method(self):
        IndexManager._instance = None

    @pytest.mark.parametrize(
        "error_cls, expected",
        [(PermissionError, "permission"), (FileNotFoundError, "missing")],
    )
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_blocked_sync_records_why(
        self, mock_find, error_cls, expected, temp_db_path
    ):
        mock_find.side_effect = error_cls("Cannot access")

        manager = IndexManager(db_path=temp_db_path)
        assert manager.sync_updates() == 0
        assert manager.last_sync_blocked == expected

    @patch("apple_mail_mcp.index.sync.sync_from_disk")
    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_successful_sync_clears_a_previous_block(
        self, mock_find, mock_sync, temp_db_path
    ):
        """Granting access mid-session must clear the warning state."""
        mock_find.side_effect = PermissionError("Cannot access")
        manager = IndexManager(db_path=temp_db_path)
        manager.sync_updates()
        assert manager.last_sync_blocked == "permission"

        mock_find.side_effect = None
        mock_find.return_value = Path("/fake/mail")
        mock_result = MagicMock()
        mock_result.total_changes = 3
        mock_sync.return_value = mock_result

        assert manager.sync_updates() == 3
        assert manager.last_sync_blocked is None


class TestUpgradeBelongsToTheSync:
    """The schema upgrade clears the index. Only a sync that can read
    the Mail store fills it again, so only that sync may run it."""

    def teardown_method(self):
        IndexManager._instance = None

    @pytest.fixture(autouse=True)
    def _no_configured_exclusions(self):
        with patch(
            "apple_mail_mcp.index.accounts.resolve_excluded_account_uuids",
            return_value=set(),
        ):
            yield

    @pytest.fixture
    def v5_index(self, temp_db_path) -> Path:
        from apple_mail_mcp.index.schema import init_database

        conn = init_database(temp_db_path)
        conn.execute("UPDATE schema_version SET version = 5")
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject) "
            "VALUES (1, 'acc', 'INBOX', 'Indexed before the upgrade')"
        )
        conn.commit()
        conn.close()
        return temp_db_path

    def _state(self, manager) -> tuple[int, int]:
        conn = manager._get_conn()
        rows = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        version = conn.execute("SELECT version FROM schema_version").fetchone()
        return rows, version[0]

    def test_reading_leaves_an_older_index_as_it_is(self, v5_index):
        manager = IndexManager(db_path=v5_index)
        manager.index_writer = False

        assert manager.find_email_location(1) == ("acc", "INBOX")
        assert manager.is_empty() is False
        assert self._state(manager) == (1, 5)

    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_without_access_leaves_the_index_as_it_is(
        self, mock_find, v5_index
    ):
        mock_find.side_effect = PermissionError("Cannot access")
        manager = IndexManager(db_path=v5_index)

        assert manager.sync_updates() == 0
        assert manager.last_sync_blocked == "permission"
        assert self._state(manager) == (1, 5)

    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_sync_with_access_upgrades_and_refills(
        self, mock_find, v5_index, tmp_path
    ):
        from apple_mail_mcp.index.schema import SCHEMA_VERSION

        mail_dir = tmp_path / "Mail" / "V10"
        messages = mail_dir / "acc" / "INBOX.mbox" / "Sub.mbox" / "Data"
        messages.mkdir(parents=True)
        (messages / "7.emlx").write_bytes(
            b"100\nFrom: a@b.c\nSubject: Nested\n\nBody text"
        )
        mock_find.return_value = mail_dir
        manager = IndexManager(db_path=v5_index)

        assert manager.sync_updates() == 1
        assert self._state(manager) == (1, SCHEMA_VERSION)
        assert manager.find_email_location(7) == ("acc", "INBOX/Sub")
        assert manager.find_email_location(1) is None

    @patch("apple_mail_mcp.index.disk.find_mail_directory")
    def test_build_upgrades(self, mock_find, v5_index, tmp_path):
        from apple_mail_mcp.index.schema import SCHEMA_VERSION

        mail_dir = tmp_path / "Mail" / "V10"
        mail_dir.mkdir(parents=True)
        mock_find.return_value = mail_dir
        manager = IndexManager(db_path=v5_index)

        manager.build_from_disk()
        assert self._state(manager) == (0, SCHEMA_VERSION)


class TestIdentityMailboxResolution:
    """manager.py lookups resolve the mailbox hint with identity
    semantics: exact → unambiguous leaf, never a subtree (#107)."""

    @pytest.fixture(autouse=True)
    def _no_configured_exclusions(self):
        # Lookups resolve account exclusions lazily; keep the user's
        # config (and JXA) out of these tests.
        with patch(
            "apple_mail_mcp.index.accounts.resolve_excluded_account_uuids",
            return_value=set(),
        ):
            yield

    def teardown_method(self):
        IndexManager._instance = None

    def _manager(self, temp_db_path, rows):
        manager = IndexManager(db_path=temp_db_path)
        conn = manager._get_conn()
        for msg_id, mbox in rows:
            conn.execute(
                "INSERT INTO emails (message_id, account, mailbox, emlx_path) "
                "VALUES (?, 'uuid-1', ?, ?)",
                (msg_id, mbox, f"/{mbox}/{msg_id}.emlx"),
            )
        conn.commit()
        return manager, conn

    def test_delete_parent_name_never_deletes_subtree(self, temp_db_path):
        manager, conn = self._manager(
            temp_db_path,
            [(42, "Ablage"), (42, "Ablage/Nebenkosten"), (42, "Ablage/X")],
        )

        assert manager.delete_email(42, mailbox="Ablage") == 1

        left = sorted(
            r["mailbox"]
            for r in conn.execute("SELECT mailbox FROM emails").fetchall()
        )
        assert left == ["Ablage/Nebenkosten", "Ablage/X"]

    def test_delete_container_name_deletes_nothing(self, temp_db_path):
        manager, conn = self._manager(
            temp_db_path, [(42, "[Gmail]/Spam"), (42, "[Gmail]/All Mail")]
        )
        assert manager.delete_email(42, mailbox="[Gmail]") == 0
        count = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        assert count == 2

    def test_leaf_and_case_insensitive(self, temp_db_path):
        manager, _ = self._manager(temp_db_path, [(42, "Ablage/Nebenkosten")])
        assert manager.find_email_location(42, mailbox="nebenkosten") == (
            "uuid-1",
            "Ablage/Nebenkosten",
        )
        assert str(manager.find_email_path(42, mailbox="NEBENKOSTEN")) == (
            "/Ablage/Nebenkosten/42.emlx"
        )

    def test_case_insensitive_exact(self, temp_db_path):
        """Previously compared byte-exactly while search used LOWER()."""
        manager, _ = self._manager(temp_db_path, [(42, "INBOX")])
        assert manager.find_email_location(42, mailbox="Inbox") == (
            "uuid-1",
            "INBOX",
        )

    def test_nfc_hint_matches_nfd_storage(self, temp_db_path):
        import unicodedata

        nfd = unicodedata.normalize("NFD", "Gelöscht")
        manager, _ = self._manager(temp_db_path, [(42, nfd)])
        nfc = unicodedata.normalize("NFC", "Gelöscht")
        assert manager.find_email_location(42, mailbox=nfc) == ("uuid-1", nfd)

    def test_ambiguous_leaf_raises(self, temp_db_path):
        from apple_mail_mcp.index.mailbox_resolver import (
            AmbiguousMailboxError,
        )

        manager, conn = self._manager(
            temp_db_path, [(42, "Archive/Ablage"), (42, "Projekte/Ablage")]
        )
        with pytest.raises(AmbiguousMailboxError):
            manager.delete_email(42, mailbox="Ablage")
        with pytest.raises(AmbiguousMailboxError):
            manager.find_email_path(42, mailbox="Ablage")
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 2

    def test_message_id_settles_a_shared_leaf(self, temp_db_path):
        """Two mailboxes share the leaf, one holds the message: the
        ID picks it, and a delete removes that row alone."""
        manager, conn = self._manager(
            temp_db_path, [(42, "Old/Archive"), (7, "Clients/Archive")]
        )
        assert manager.find_email_location(42, mailbox="Archive") == (
            "uuid-1",
            "Old/Archive",
        )
        assert str(manager.find_email_path(7, mailbox="archive")) == (
            "/Clients/Archive/7.emlx"
        )
        assert manager.get_email_attachments(42, mailbox="Archive") is None
        assert manager.delete_email(42, mailbox="Archive") == 1
        left = [r[0] for r in conn.execute("SELECT mailbox FROM emails")]
        assert left == ["Clients/Archive"]

    def test_shared_leaf_error_names_only_the_holders(self, temp_db_path):
        from apple_mail_mcp.index.mailbox_resolver import (
            AmbiguousMailboxError,
        )

        manager, _ = self._manager(
            temp_db_path,
            [(42, "Old/Archive"), (42, "Clients/Archive"), (7, "New/Archive")],
        )
        with pytest.raises(AmbiguousMailboxError) as exc:
            manager.find_email_location(42, mailbox="Archive")
        assert exc.value.candidates == ["Clients/Archive", "Old/Archive"]

    def test_attachments_by_leaf(self, temp_db_path):
        manager, conn = self._manager(
            temp_db_path, [(42, "Ablage/Nebenkosten")]
        )
        conn.execute(
            "INSERT INTO attachments (email_rowid, filename) "
            "SELECT rowid, 'a.pdf' FROM emails"
        )
        conn.commit()
        atts = manager.get_email_attachments(42, mailbox="Nebenkosten")
        assert [a["filename"] for a in atts] == ["a.pdf"]

    def test_indexed_ids_by_leaf(self, temp_db_path):
        manager, _ = self._manager(
            temp_db_path, [(1, "Ablage/Nebenkosten"), (2, "Ablage/X")]
        )
        assert manager.get_indexed_message_ids(
            account="uuid-1", mailbox="nebenkosten"
        ) == {1}

    def test_rebuild_mailbox_matches_full_path_only(self, temp_db_path):
        """rebuild --mailbox DELETEs: a leaf fallback could pick some
        other folder, so only the full path counts there."""
        manager, conn = self._manager(
            temp_db_path, [(1, "Ablage/Nebenkosten"), (2, "INBOX")]
        )
        with patch.object(manager, "build_from_disk", return_value=0):
            manager.rebuild(account="uuid-1", mailbox="Nebenkosten")
            assert (
                conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 2
            )
            manager.rebuild(account="uuid-1", mailbox="ablage/nebenkosten")
        left = [r[0] for r in conn.execute("SELECT mailbox FROM emails")]
        assert left == ["INBOX"]

    def test_hidden_account_never_named_in_ambiguity_error(self, temp_db_path):
        """A passive server never runs build/sync/watcher, so the cached
        exclusion set stays empty — the lookup must resolve it itself,
        or an ambiguity error names a hidden account's folders."""
        from apple_mail_mcp.index.mailbox_resolver import (
            AmbiguousMailboxError,
        )

        manager = IndexManager(db_path=temp_db_path)
        manager.index_writer = False
        assert manager._exclude_account_uuids == set()
        conn = manager._get_conn()
        for acct, mbox in [
            ("visible", "Public/Archive"),
            ("visible", "Other/Archive"),
            ("hidden", "Secret Acquisition/Archive"),
        ]:
            conn.execute(
                "INSERT INTO emails (message_id, account, mailbox) "
                "VALUES (1, ?, ?)",
                (acct, mbox),
            )
        conn.commit()

        with patch(
            "apple_mail_mcp.index.accounts.resolve_excluded_account_uuids",
            return_value={"hidden"},
        ):
            with pytest.raises(AmbiguousMailboxError) as exc:
                manager.find_email_path(1, mailbox="Archive")
            assert "Secret" not in str(exc.value)
            # A message none of them hold is simply not found.
            assert manager.find_email_path(999, mailbox="Archive") is None
            # With one visible candidate left, the leaf is unambiguous.
            conn.execute("DELETE FROM emails WHERE mailbox = 'Other/Archive'")
            conn.commit()
            assert manager.find_email_location(1, mailbox="Archive") == (
                "visible",
                "Public/Archive",
            )
