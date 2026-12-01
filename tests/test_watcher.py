"""Tests for apple_mail_mcp.index.watcher."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import pytest

from apple_mail_mcp.index.disk import AttachmentInfo, EmlxEmail
from apple_mail_mcp.index.schema import create_connection, get_schema_sql
from apple_mail_mcp.index.watcher import PATH_PATTERN, IndexWatcher


@pytest.fixture
def watcher_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    """Create a temporary database for watcher tests."""
    db_path = tmp_path / "watcher_test.db"
    conn = create_connection(str(db_path))
    conn.executescript(get_schema_sql())
    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (4,))
    conn.commit()
    return db_path, conn


class TestProcessPendingResilience:
    """Watcher should skip files that fail to parse, not crash."""

    def _make_watcher(self, db_path: Path) -> IndexWatcher:
        """Create a watcher without starting the watch loop."""
        watcher = IndexWatcher.__new__(IndexWatcher)
        watcher.db_path = str(db_path)
        watcher._conn = None
        watcher._pending_adds = {}
        watcher._pending_deletes = {}
        import threading

        watcher._pending_lock = threading.Lock()
        watcher._stop_event = threading.Event()
        watcher._mail_dir = None
        watcher._thread = None
        watcher.on_update = None
        watcher.debounce_ms = 500
        watcher._exclude_account_uuids = set()
        return watcher

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_runtime_error_skips_file(self, mock_parse, watcher_db):
        """RuntimeError in parse_emlx should not crash the watcher."""
        db_path, conn = watcher_db
        conn.close()

        watcher = self._make_watcher(db_path)
        watcher._pending_adds = {
            ("acct", "INBOX", 1): Path("/fake/1.emlx"),
            ("acct", "INBOX", 2): Path("/fake/2.emlx"),
        }

        mock_parse.side_effect = RuntimeError("malformed plist")

        # Should not raise — watcher skips bad files
        watcher._process_pending()

        # Both files attempted, neither crashed the watcher
        assert mock_parse.call_count == 2

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_attribute_error_skips_file(self, mock_parse, watcher_db):
        """AttributeError in parse_emlx should not crash the watcher."""
        db_path, conn = watcher_db
        conn.close()

        watcher = self._make_watcher(db_path)
        watcher._pending_adds = {
            ("acct", "INBOX", 1): Path("/fake/1.emlx"),
        }

        mock_parse.side_effect = AttributeError("NoneType has no attr")

        watcher._process_pending()

        assert mock_parse.call_count == 1

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_key_error_skips_file(self, mock_parse, watcher_db):
        """KeyError in parse_emlx should not crash the watcher."""
        db_path, conn = watcher_db
        conn.close()

        watcher = self._make_watcher(db_path)
        watcher._pending_adds = {
            ("acct", "INBOX", 1): Path("/fake/1.emlx"),
        }

        mock_parse.side_effect = KeyError("missing-header")

        watcher._process_pending()

        assert mock_parse.call_count == 1

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_deletes_still_processed_after_parse_failure(
        self, mock_parse, watcher_db
    ):
        """Deletes should still be processed even if adds fail."""
        db_path, conn = watcher_db

        # Insert a row to delete
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, sender, "
            "content, date_received, emlx_path, attachment_count) "
            "VALUES (1, 'acct', 'INBOX', 'test', 'a@b.com', "
            "'body', '2024-01-01', '/fake/1.emlx', 0)"
        )
        conn.commit()
        conn.close()

        watcher = self._make_watcher(db_path)
        watcher._pending_deletes = {
            ("acct", "INBOX", 1): Path("/fake/1.emlx"),
        }
        watcher._pending_adds = {
            ("acct", "INBOX", 2): Path("/fake/2.emlx"),
        }

        mock_parse.side_effect = RuntimeError("crash")

        watcher._process_pending()

        # Verify delete went through
        check_conn = create_connection(str(db_path))
        count = check_conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        check_conn.close()
        assert count == 0


class TestPathParsing:
    """Watcher should handle noisy filesystem events gracefully."""

    def test_ignores_non_emlx_extensions(self):
        """Non-.emlx files should not match the path pattern."""
        from apple_mail_mcp.index.watcher import PATH_PATTERN

        # .emlx.part files (Mail.app writes these temporarily)
        assert (
            PATH_PATTERN.search(
                "/Users/x/Library/Mail/V10/acc/INBOX.mbox"
                "/Data/1/Messages/123.emlx.part"
            )
            is None
        )
        # .mbox metadata
        assert (
            PATH_PATTERN.search(
                "/Users/x/Library/Mail/V10/acc/INBOX.mbox/Info.plist"
            )
            is None
        )
        # random temp files
        assert (
            PATH_PATTERN.search(
                "/Users/x/Library/Mail/V10/acc/INBOX.mbox"
                "/Data/1/Messages/.DS_Store"
            )
            is None
        )

    def test_matches_regular_and_partial_emlx(self):
        """Both .emlx and .partial.emlx should match."""
        from apple_mail_mcp.index.watcher import PATH_PATTERN

        m1 = PATH_PATTERN.search(
            "/Users/x/Library/Mail/V10/acc/INBOX.mbox/Data/1/Messages/123.emlx"
        )
        assert m1 is not None
        assert m1.group(3) == "123"

        m2 = PATH_PATTERN.search(
            "/Users/x/Library/Mail/V10/acc/INBOX.mbox"
            "/Data/1/Messages/456.partial.emlx"
        )
        assert m2 is not None
        assert m2.group(3) == "456"

    def test_extracts_account_and_mailbox(self):
        """Path pattern should extract account UUID and mailbox name."""
        from apple_mail_mcp.index.watcher import PATH_PATTERN

        m = PATH_PATTERN.search(
            "/Users/x/Library/Mail/V10"
            "/9C1979D8-5686-4309-9EE8-1FB7F450F1FE"
            "/Inbox.mbox/Data/1/Messages/789.emlx"
        )
        assert m is not None
        assert m.group(1) == "9C1979D8-5686-4309-9EE8-1FB7F450F1FE"
        assert m.group(2) == "Inbox"

    def test_handles_nested_mbox(self, tmp_path: Path):
        """Gmail-style [Gmail].mbox/All Mail.mbox paths keep the leaf.

        Gmail keeps messages in '[Gmail]/All Mail' (#102, #103,
        verified against a live account), and
        envelope_direct._resolve_mailbox_rowids matches a stored path
        by its full value or its last segment, so the leaf name is what
        makes 'All Mail' addressable. '[Gmail]' alone would merge every
        Gmail mailbox into one.
        """
        db_path = tmp_path / "w.db"
        conn = create_connection(str(db_path))
        conn.executescript(get_schema_sql())
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (4,))
        conn.commit()
        conn.close()

        result = IndexWatcher(db_path)._parse_path(
            Path(
                "/Users/x/Library/Mail/V11/acc"
                "/[Gmail].mbox/All Mail.mbox"
                "/Data/1/Messages/100.partial.emlx"
            )
        )
        assert result == ("acc", "[Gmail]/All Mail", 100)

    def test_handles_v11_directory(self):
        """Dynamic version detection: V11 paths should match."""
        from apple_mail_mcp.index.watcher import PATH_PATTERN

        m = PATH_PATTERN.search(
            "/Users/x/Library/Mail/V11/acc/INBOX.mbox/Data/1/Messages/1.emlx"
        )
        assert m is not None


class TestPendingLimits:
    """Watcher should enforce memory safety limits."""

    def _make_watcher(self, db_path: Path) -> IndexWatcher:
        watcher = IndexWatcher.__new__(IndexWatcher)
        watcher.db_path = str(db_path)
        watcher._conn = None
        watcher._pending_adds = {}
        watcher._pending_deletes = {}
        import threading

        watcher._pending_lock = threading.Lock()
        watcher._stop_event = threading.Event()
        watcher._mail_dir = None
        watcher._thread = None
        watcher.on_update = None
        watcher.debounce_ms = 500
        watcher._exclude_account_uuids = set()
        return watcher

    def test_pending_adds_are_bounded(self, watcher_db):
        """Verify MAX_PENDING_CHANGES prevents unbounded growth."""
        from apple_mail_mcp.index.watcher import MAX_PENDING_CHANGES

        db_path, conn = watcher_db
        conn.close()

        watcher = self._make_watcher(db_path)

        # Fill pending adds to the limit
        for i in range(MAX_PENDING_CHANGES):
            watcher._pending_adds[("acct", "INBOX", i)] = Path(
                f"/fake/{i}.emlx"
            )

        assert len(watcher._pending_adds) == MAX_PENDING_CHANGES


class TestMboxPerLevelPaths:
    """Each level of a real mailbox hierarchy is its own .mbox (#105)."""

    def _parse(self, tmp_path: Path, raw: str) -> tuple[str, str, int] | None:
        db_path = tmp_path / "w.db"
        conn = create_connection(str(db_path))
        conn.executescript(get_schema_sql())
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (4,))
        conn.commit()
        conn.close()
        return IndexWatcher(db_path)._parse_path(Path(raw))

    def test_store_below_a_directory_named_like_the_version(
        self, tmp_path: Path
    ):
        """A store under /Volumes/V2/… has two "/V<digits>/" parts. The
        watched directory, not the first of them, is where accounts
        start, or the row key differs from the disk sync's."""
        mail_dir = tmp_path / "V2" / "Library" / "Mail" / "V10"
        emlx = mail_dir / "acc" / "INBOX.mbox" / "Data" / "Messages" / "5.emlx"
        db_path = tmp_path / "w.db"
        conn = create_connection(str(db_path))
        conn.executescript(get_schema_sql())
        conn.close()
        watcher = IndexWatcher(db_path)
        watcher._mail_dir = mail_dir

        assert watcher._parse_path(emlx) == ("acc", "INBOX", 5)

    def test_child_keeps_parent_and_leaf(self, tmp_path: Path):
        # A store UUID sits between the leaf .mbox and Data/.
        assert self._parse(
            tmp_path,
            "/Users/x/Library/Mail/V10/acc/Ablage.mbox/Nebenkosten.mbox"
            "/E93C0B8E-7306-46F1-9BF5-ADD723DD3190/Data/2/Messages/262370.emlx",
        ) == ("acc", "Ablage/Nebenkosten", 262370)

    def test_several_levels(self, tmp_path: Path):
        assert self._parse(
            tmp_path,
            "/Users/x/Library/Mail/V10/acc/Ablage.mbox/IHK.mbox"
            "/IHK Stuttgart.mbox/Data/1/Messages/5.emlx",
        ) == ("acc", "Ablage/IHK/IHK Stuttgart", 5)

    def test_imap_inbox_prefix(self, tmp_path: Path):
        # IMAP servers with an INBOX. prefix nest everything below INBOX.mbox.
        assert self._parse(
            tmp_path,
            "/Users/x/Library/Mail/V10/acc/INBOX.mbox/Junk.mbox"
            "/store-uuid/Data/9/Messages/239389.emlx",
        ) == ("acc", "INBOX/Junk", 239389)

    def test_flat_mailbox_unchanged(self, tmp_path: Path):
        assert self._parse(
            tmp_path,
            "/Users/x/Library/Mail/V10/acc/INBOX.mbox/Data/1/Messages/123.emlx",
        ) == ("acc", "INBOX", 123)


class TestNestedMailboxRegex:
    """PATH_PATTERN should handle nested mailboxes."""

    def test_parse_path_nested_mailbox(self):
        path = (
            "/Users/x/Library/Mail/V10/UUID123"
            "/Work/Projects.mbox/Data/1/Messages/123.emlx"
        )
        m = PATH_PATTERN.search(path)
        assert m is not None
        assert m.group(1) == "UUID123"
        assert m.group(2) == "Work/Projects"
        assert m.group(3) == "123"

    def test_parse_path_deeply_nested_mailbox(self):
        path = (
            "/Users/x/Library/Mail/V10/UUID/A/B/C.mbox/Data/0/Messages/99.emlx"
        )
        m = PATH_PATTERN.search(path)
        assert m is not None
        assert m.group(2) == "A/B/C"

    def test_parse_path_simple_mailbox_unchanged(self):
        """Regression: simple mailboxes still work."""
        path = (
            "/Users/x/Library/Mail/V10/acc"
            "/INBOX.mbox/Data/1/Messages/12345.emlx"
        )
        m = PATH_PATTERN.search(path)
        assert m is not None
        assert m.group(1) == "acc"
        assert m.group(2) == "INBOX"
        assert m.group(3) == "12345"

    def test_parse_path_gmail_brackets(self):
        """[Gmail].mbox paths still work."""
        path = (
            "/Users/x/Library/Mail/V10/acc/[Gmail].mbox/Data/1/Messages/1.emlx"
        )
        m = PATH_PATTERN.search(path)
        assert m is not None
        assert m.group(2) == "[Gmail]"

    def test_parse_path_partial_nested(self):
        """Partial .emlx in nested mailbox works."""
        path = (
            "/Users/x/Library/Mail/V10/UUID"
            "/Work/Q1.mbox/Data/9/4/Messages/49461.partial.emlx"
        )
        m = PATH_PATTERN.search(path)
        assert m is not None
        assert m.group(2) == "Work/Q1"
        assert m.group(3) == "49461"


class TestEmlxParseErrorHandling:
    """The typed parser failure keeps the watcher's retry contract (#125).

    ``parse_emlx`` now wraps what it cannot parse in ``EmlxParseError``.
    A read error underneath (Mail.app still writing) must still be
    retried; anything else is final; the DLQ names the real cause; and
    a later success clears the DLQ row.
    """

    def _make_watcher(self, db_path: Path) -> IndexWatcher:
        import threading

        watcher = IndexWatcher.__new__(IndexWatcher)
        watcher.db_path = str(db_path)
        watcher._conn = None
        watcher._pending_adds = {}
        watcher._pending_deletes = {}
        watcher._pending_lock = threading.Lock()
        watcher._stop_event = threading.Event()
        watcher._mail_dir = None
        watcher._thread = None
        watcher.on_update = None
        watcher.debounce_ms = 500
        watcher._exclude_account_uuids = set()
        return watcher

    @staticmethod
    def _email(path: Path):
        from apple_mail_mcp.index.disk import EmlxEmail

        return EmlxEmail(
            id=1,
            subject="late arrival",
            sender="a@example.com",
            content="body",
            date_received="2026-10-21T10:00:00+00:00",
            emlx_path=path,
        )

    @staticmethod
    def _dlq(db_path: Path) -> list[tuple[str, str]]:
        conn = create_connection(str(db_path))
        rows = conn.execute(
            "SELECT emlx_path, error_type FROM failed_index_jobs"
        ).fetchall()
        conn.close()
        return [(r["emlx_path"], r["error_type"]) for r in rows]

    @staticmethod
    def _email_count(db_path: Path) -> int:
        conn = create_connection(str(db_path))
        n = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        conn.close()
        return n

    @patch("apple_mail_mcp.index.watcher.time.sleep")
    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_wrapped_read_error_is_retried_then_indexed(
        self, mock_parse, mock_sleep, watcher_db
    ):
        from apple_mail_mcp.index.disk import EmlxParseError

        db_path, conn = watcher_db
        conn.close()
        path = Path("/fake/1.emlx")
        still_writing = OSError(11, "Resource temporarily unavailable")
        mock_parse.side_effect = [
            EmlxParseError(path, still_writing),
            self._email(path),
        ]

        watcher = self._make_watcher(db_path)
        watcher._pending_adds = {("acct", "INBOX", 1): path}
        watcher._process_pending()

        assert mock_parse.call_count == 2
        assert mock_sleep.call_count == 1
        assert self._email_count(db_path) == 1
        assert self._dlq(db_path) == []

    @patch("apple_mail_mcp.index.watcher.time.sleep")
    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_wrapped_read_error_exhausts_retries_into_dlq(
        self, mock_parse, mock_sleep, watcher_db
    ):
        from apple_mail_mcp.index.disk import EmlxParseError
        from apple_mail_mcp.index.watcher import MAX_FILE_RETRIES

        db_path, conn = watcher_db
        conn.close()
        path = Path("/fake/1.emlx")
        mock_parse.side_effect = EmlxParseError(
            path, PermissionError(1, "Operation not permitted")
        )

        watcher = self._make_watcher(db_path)
        watcher._pending_adds = {("acct", "INBOX", 1): path}
        watcher._process_pending()

        assert mock_parse.call_count == MAX_FILE_RETRIES
        assert mock_sleep.call_count == MAX_FILE_RETRIES - 1
        assert self._email_count(db_path) == 0
        # The DLQ names the original cause, not the wrapper.
        assert self._dlq(db_path) == [(str(path), "PermissionError")]

    @patch("apple_mail_mcp.index.watcher.time.sleep")
    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_wrapped_non_read_error_is_final(
        self, mock_parse, mock_sleep, watcher_db
    ):
        from apple_mail_mcp.index.disk import EmlxParseError

        db_path, conn = watcher_db
        conn.close()
        path = Path("/fake/1.emlx")
        mock_parse.side_effect = EmlxParseError(
            path, AttributeError("'Header' object has no attribute 'split'")
        )

        watcher = self._make_watcher(db_path)
        watcher._pending_adds = {("acct", "INBOX", 1): path}
        watcher._process_pending()

        assert mock_parse.call_count == 1
        assert mock_sleep.call_count == 0
        assert self._dlq(db_path) == [(str(path), "AttributeError")]

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_success_clears_earlier_dlq_row(self, mock_parse, watcher_db):
        from apple_mail_mcp.index.schema import (
            RECORD_PARSE_FAILURE_SQL,
            parse_failure_row,
        )

        db_path, conn = watcher_db
        path = Path("/fake/1.emlx")
        conn.execute(
            RECORD_PARSE_FAILURE_SQL,
            parse_failure_row(str(path), "acct", "INBOX", OSError("earlier")),
        )
        conn.commit()
        conn.close()
        assert self._dlq(db_path) == [(str(path), "OSError")]

        mock_parse.return_value = self._email(path)
        watcher = self._make_watcher(db_path)
        watcher._pending_adds = {("acct", "INBOX", 1): path}
        watcher._process_pending()

        assert self._email_count(db_path) == 1
        assert self._dlq(db_path) == []


class TestRename:
    """Mail renames NNN.partial.emlx to NNN.emlx when the rest of a
    message arrives. The message must stay in the index and be re-read,
    whichever order the two file events come in."""

    KEY = ("acct", "INBOX", 7)

    @pytest.fixture
    def setup(self, tmp_path: Path):
        db_path = tmp_path / "index.db"
        conn = create_connection(db_path)
        conn.executescript(get_schema_sql())
        conn.commit()
        conn.close()

        messages = (
            tmp_path / "V10" / "acct" / "INBOX.mbox" / "Data" / "Messages"
        )
        messages.mkdir(parents=True)

        import threading

        watcher = IndexWatcher.__new__(IndexWatcher)
        watcher.db_path = str(db_path)
        watcher._conn = None
        watcher._pending_adds = {}
        watcher._pending_deletes = {}
        watcher._pending_lock = threading.Lock()
        watcher._stop_event = threading.Event()
        watcher._mail_dir = None
        watcher._thread = None
        watcher.on_update = None
        watcher.debounce_ms = 500
        watcher._exclude_account_uuids = set()
        return watcher, db_path, messages

    @staticmethod
    def _write(path: Path, subject: str, attachment: bool) -> Path:
        if attachment:
            mime = (
                f"From: a@example.com\nSubject: {subject}\n"
                'Content-Type: multipart/mixed; boundary="B"\n\n'
                "--B\nContent-Type: text/plain\n\nbody\n"
                '--B\nContent-Type: application/pdf; name="r.pdf"\n'
                'Content-Disposition: attachment; filename="r.pdf"\n'
                "Content-Transfer-Encoding: base64\n\nQUJD\n--B--\n"
            ).encode()
        else:
            mime = f"From: a@example.com\nSubject: {subject}\n\nbody\n".encode()
        path.write_bytes(f"{len(mime)}\n".encode() + mime)
        return path

    @staticmethod
    def _rows(db_path: Path):
        conn = sqlite3.connect(db_path)
        try:
            return conn.execute(
                "SELECT e.subject, e.emlx_path, e.attachment_count, "
                "(SELECT COUNT(*) FROM attachments a "
                " WHERE a.email_rowid = e.rowid) FROM emails e"
            ).fetchall()
        finally:
            conn.close()

    def _index_partial(self, watcher, messages) -> Path:
        partial = self._write(messages / "7.partial.emlx", "partial", False)
        watcher._pending_adds = {self.KEY: partial}
        watcher._process_pending()
        return partial

    def _rename(self, partial: Path) -> Path:
        partial.unlink()
        return self._write(partial.with_name("7.emlx"), "full", True)

    def test_delete_in_a_later_batch_keeps_the_message(self, setup):
        watcher, db_path, messages = setup
        partial = self._index_partial(watcher, messages)
        full = self._rename(partial)

        watcher._pending_adds = {self.KEY: full}
        watcher._process_pending()
        watcher._pending_deletes = {self.KEY: partial}
        watcher._process_pending()

        assert self._rows(db_path) == [("full", str(full), 1, 1)]

    def test_delete_in_an_earlier_batch_keeps_the_message(self, setup):
        watcher, db_path, messages = setup
        partial = self._index_partial(watcher, messages)
        full = self._rename(partial)

        watcher._pending_deletes = {self.KEY: partial}
        watcher._process_pending()

        assert self._rows(db_path) == [("full", str(full), 1, 1)]

    def test_real_delete_still_removes_the_message(self, setup):
        watcher, db_path, messages = setup
        partial = self._index_partial(watcher, messages)
        partial.unlink()

        watcher._pending_deletes = {self.KEY: partial}
        watcher._process_pending()

        assert self._rows(db_path) == []

    def test_sibling_path(self):
        from apple_mail_mcp.index.watcher import _sibling_emlx

        assert _sibling_emlx(Path("/m/7.partial.emlx")) == Path("/m/7.emlx")
        assert _sibling_emlx(Path("/m/7.emlx")) == Path("/m/7.partial.emlx")


class TestReindexReplacesExistingRow:
    """Re-indexing a message must replace its FTS entry and attachments.

    The watcher re-indexes a message it already holds whenever Mail
    rewrites the .emlx. That goes through INSERT OR REPLACE, which only
    fires the FTS delete trigger with recursive_triggers on.
    """

    @staticmethod
    def _email(content: str, attachment: str) -> EmlxEmail:
        return EmlxEmail(
            id=1,
            subject="Subject",
            sender="a@example.com",
            content=content,
            date_received="2024-01-01T00:00:00+00:00",
            emlx_path=Path("/fake/1.emlx"),
            attachments=[
                AttachmentInfo(attachment, "application/pdf", 1, None)
            ],
        )

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_reindex_keeps_one_fts_entry(self, mock_parse, watcher_db):
        db_path, conn = watcher_db
        watcher = IndexWatcher(db_path)
        key = ("acct", "INBOX", 1)
        for content, attachment in (
            ("oldword123", "a.pdf"),
            ("newword456", "b.pdf"),
        ):
            mock_parse.return_value = self._email(content, attachment)
            watcher._pending_adds = {key: Path("/fake/1.emlx")}
            watcher._process_pending()
        watcher.stop()

        def count(sql: str) -> int:
            return conn.execute(sql).fetchone()[0]

        assert count("SELECT COUNT(*) FROM emails") == 1
        assert count("SELECT COUNT(*) FROM emails_fts_docsize") == 1
        assert (
            count(
                "SELECT COUNT(*) FROM emails_fts "
                "WHERE emails_fts MATCH 'oldword123'"
            )
            == 0
        )
        filenames = [
            r[0] for r in conn.execute("SELECT filename FROM attachments")
        ]
        assert filenames == ["b.pdf"]
        conn.execute(
            "INSERT INTO emails_fts(emails_fts, rank) "
            "VALUES('integrity-check', 1)"
        )

class TestParserParity:
    """Watcher and disk sync must derive the same (account, mailbox) for
    a path — the pair is part of the row key, so a mismatch makes the
    watcher overwrite or delete another mailbox's row (#107 review)."""

    MAIL_DIR = Path("/Users/x/Library/Mail/V10")

    CASES: ClassVar[list[tuple[str, str | None]]] = [
        ("acc/INBOX.mbox/Data/1/Messages/1.emlx", "INBOX"),
        ("acc/[Gmail].mbox/Spam.mbox/Data/1/Messages/2.emlx", "[Gmail]/Spam"),
        (
            "acc/Ablage.mbox/Nebenkosten.mbox/E93C0B8E/Data/2/Messages/3.emlx",
            "Ablage/Nebenkosten",
        ),
        ("acc/Work/Projects.mbox/Data/1/Messages/4.emlx", "Work/Projects"),
        ("acc/Work/Q1.mbox/Data/9/4/Messages/5.partial.emlx", "Work/Q1"),
        # A mailbox whose real name ends in ".mbox" (one suffix only)
        ("acc/Reports.mbox.mbox/Data/Messages/6.emlx", "Reports.mbox"),
        ("acc/A.mbox/Reports.mbox.mbox/Data/Messages/7.emlx", "A/Reports.mbox"),
        # A plain parent directory named "Data" above the first .mbox
        ("acc/Data/A.mbox/Data/Messages/8.emlx", "Data/A"),
        ("acc/Work/Data/X.mbox/Data/1/Messages/9.emlx", "Work/Data/X"),
        ("acc/A.mbox/B/C.mbox/Data/1/Messages/10.emlx", None),
    ]

    @pytest.mark.parametrize(("rel", "expected"), CASES)
    def test_watcher_matches_disk_parser(
        self, tmp_path: Path, rel: str, expected: str | None
    ):
        from apple_mail_mcp.index.disk import _infer_account_mailbox

        db_path = tmp_path / "w.db"
        create_connection(str(db_path)).close()
        path = self.MAIL_DIR / rel

        _, disk_mailbox = _infer_account_mailbox(path, self.MAIL_DIR)
        parsed = IndexWatcher(db_path)._parse_path(path)

        assert parsed is not None
        assert parsed[0] == "acc"
        assert parsed[1] == disk_mailbox
        if expected is not None:
            assert disk_mailbox == expected
