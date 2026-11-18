"""An index that is behind says so, and attachment lookups forgive
what a caller cannot see: filename case, doubled spaces, term order."""

from __future__ import annotations

import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apple_mail_mcp import server
from apple_mail_mcp.index import IndexLock
from apple_mail_mcp.index.disk import EmlxEmail, get_attachment_content
from apple_mail_mcp.index.schema import create_connection, get_schema_sql
from apple_mail_mcp.index.search import SearchResult, search_attachments
from apple_mail_mcp.index.watcher import IndexWatcher


class _Manager:
    """An index with one matching email and a settable last sync."""

    def __init__(self, db_path: Path, last_sync: datetime | None, hits=1):
        self.db_path = db_path
        self._last_sync = last_sync
        self._hits = hits

    def has_index(self):
        return True

    def is_empty(self):
        return False

    def last_sync_time(self):
        return self._last_sync

    def search(self, query, **kwargs):
        return [
            SearchResult(
                id=7,
                account="UUID",
                mailbox="INBOX",
                subject="Budget",
                sender="a@example.com",
                content_snippet="…",
                date_received="2026-10-20T10:00:00+00:00",
                score=1.0,
            )
        ][: self._hits]


@pytest.fixture
def search_with(monkeypatch):
    """Run server.search() against a given manager."""
    acct_map = MagicMock()
    acct_map.ensure_loaded = AsyncMock()
    acct_map.name_to_uuid.return_value = None
    acct_map.names_to_uuids.return_value = set()
    acct_map.uuid_to_name.return_value = "Work"
    monkeypatch.setattr(server, "_get_account_map", lambda: acct_map)

    async def run(manager, **kwargs):
        monkeypatch.setattr(server, "_get_index_manager", lambda: manager)
        return await server.search("budget", scope="subject", **kwargs)

    return run


HOURS_AGO = datetime.now() - timedelta(hours=30)


class TestSearchSaysWhenTheIndexIsBehind:
    @pytest.mark.asyncio
    async def test_recent_sync_returns_a_plain_list(
        self, search_with, tmp_path
    ):
        manager = _Manager(tmp_path / "index.db", datetime.now())
        result = await search_with(manager)
        assert isinstance(result, list) and result[0]["id"] == 7

    @pytest.mark.asyncio
    async def test_old_sync_and_no_writer_adds_a_note(
        self, search_with, tmp_path
    ):
        manager = _Manager(tmp_path / "index.db", HOURS_AGO)
        result = await search_with(manager)
        assert result["result"][0]["id"] == 7
        assert f"{HOURS_AGO:%Y-%m-%d %H:%M}" in result["note"]
        assert "30 hours ago" in result["note"]
        assert "get_emails()" in result["note"]
        assert "apple-mail-mcp sync" in result["note"]

    @pytest.mark.asyncio
    async def test_a_live_writer_means_no_note(self, search_with, tmp_path):
        db_path = tmp_path / "index.db"
        lock = IndexLock(db_path)
        assert lock.try_acquire()
        try:
            result = await search_with(_Manager(db_path, HOURS_AGO))
        finally:
            lock.release()
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_empty_result_keeps_the_keyword_hint_and_adds_the_note(
        self, search_with, tmp_path
    ):
        manager = _Manager(tmp_path / "index.db", HOURS_AGO, hits=0)
        result = await search_with(manager)
        assert result["result"] == []
        assert "keywords" in result["hint"]
        assert "last synced" in result["note"]

    @pytest.mark.asyncio
    async def test_empty_result_for_dates_past_the_last_sync(
        self, search_with, tmp_path
    ):
        """Nothing that recent is indexed, so other keywords cannot
        help: the hint is the freshness message alone."""
        manager = _Manager(tmp_path / "index.db", HOURS_AGO, hits=0)
        tomorrow = f"{datetime.now() + timedelta(days=1):%Y-%m-%d}"
        result = await search_with(manager, after=tomorrow)
        assert result["result"] == []
        assert "last synced" in result["hint"]
        assert "keywords" not in result["hint"]
        assert "note" not in result

    @pytest.mark.asyncio
    async def test_never_synced_index_is_not_annotated(
        self, search_with, tmp_path
    ):
        manager = _Manager(tmp_path / "index.db", None)
        assert isinstance(await search_with(manager), list)

    def test_a_manager_that_cannot_answer_never_breaks_search(self):
        assert server._index_freshness_note(MagicMock()) is None
        broken = MagicMock()
        broken.last_sync_time.side_effect = RuntimeError("db gone")
        assert server._index_freshness_note(broken) is None


class TestWatcherRecordsSyncTime:
    @staticmethod
    def _watcher(db_path: Path) -> IndexWatcher:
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
    def _last_sync(db_path: Path) -> str | None:
        conn = create_connection(str(db_path))
        row = conn.execute("SELECT MAX(last_sync) FROM sync_state").fetchone()
        conn.close()
        return row[0]

    @pytest.fixture
    def db_path(self, tmp_path: Path) -> Path:
        path = tmp_path / "index.db"
        conn = create_connection(str(path))
        conn.executescript(get_schema_sql())
        conn.commit()
        conn.close()
        return path

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_an_applied_batch_stamps_the_sync_time(self, mock_parse, db_path):
        path = Path("/fake/1.emlx")
        mock_parse.return_value = EmlxEmail(
            id=1,
            subject="new mail",
            sender="a@example.com",
            content="body",
            date_received="2026-10-21T10:00:00+00:00",
            emlx_path=path,
        )
        watcher = self._watcher(db_path)
        watcher._pending_adds = {("acct", "INBOX", 1): path}

        before = datetime.now()
        watcher._process_pending()

        stamped = self._last_sync(db_path)
        assert stamped is not None
        assert datetime.fromisoformat(stamped) >= before

    @patch("apple_mail_mcp.index.watcher.parse_emlx")
    def test_a_batch_that_changes_nothing_does_not(self, mock_parse, db_path):
        mock_parse.side_effect = RuntimeError("unreadable")
        watcher = self._watcher(db_path)
        watcher._pending_adds = {("acct", "INBOX", 1): Path("/fake/1.emlx")}

        watcher._process_pending()

        assert self._last_sync(db_path) is None


def _emlx_with_attachment(tmp_path: Path, filename: str) -> Path:
    mime = (
        b"From: a@example.com\n"
        b"Subject: files\n"
        b"MIME-Version: 1.0\n"
        b'Content-Type: multipart/mixed; boundary="B"\n\n'
        b"--B\nContent-Type: text/plain\n\nBody\n"
        b"--B\nContent-Type: application/pdf\n"
        b'Content-Disposition: attachment; filename="'
        + filename.encode()
        + b'"\nContent-Transfer-Encoding: base64\n\nUERGREFUQQ==\n'
        b"--B--\n"
    )
    path = tmp_path / "42.emlx"
    path.write_bytes(f"{len(mime)}\n".encode() + mime)
    return path


class TestAttachmentFilenameMatching:
    def test_doubled_spaces_and_case_do_not_matter(self, tmp_path):
        path = _emlx_with_attachment(
            tmp_path, "Guide - Testimonial  Letter.pdf"
        )
        result = get_attachment_content(path, "guide - testimonial letter.PDF")
        assert result == (b"PDFDATA", "application/pdf")

    def test_a_different_name_still_misses(self, tmp_path):
        path = _emlx_with_attachment(tmp_path, "report.pdf")
        assert get_attachment_content(path, "report-final.pdf") is None

    @pytest.mark.asyncio
    async def test_a_miss_lists_what_the_email_has(self, tmp_path, monkeypatch):
        path = _emlx_with_attachment(tmp_path, "Q3 report.pdf")
        manager = MagicMock()
        manager.has_index.return_value = True
        manager.find_email_path.return_value = path
        monkeypatch.setattr(server, "_get_index_manager", lambda: manager)

        with pytest.raises(ValueError) as exc:
            await server.get_email_attachment(42, "Q3.pdf")

        message = str(exc.value)
        assert "Attachment 'Q3.pdf' not found in email 42." in message
        assert "It has: 'Q3 report.pdf'." in message

    @pytest.mark.asyncio
    async def test_a_miss_on_an_email_without_attachments_says_so(
        self, tmp_path, monkeypatch
    ):
        mime = b"From: a@example.com\nSubject: none\n\nBody\n"
        path = tmp_path / "43.emlx"
        path.write_bytes(f"{len(mime)}\n".encode() + mime)
        manager = MagicMock()
        manager.has_index.return_value = True
        manager.find_email_path.return_value = path
        monkeypatch.setattr(server, "_get_index_manager", lambda: manager)

        with pytest.raises(ValueError, match="has no attachments"):
            await server.get_email_attachment(43, "deck.pdf")


class TestAttachmentSearchMatchesEveryTerm:
    @pytest.fixture
    def conn(self):
        conn = create_connection(":memory:")
        conn.executescript(get_schema_sql())
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject, "
            "sender, content, date_received) VALUES "
            "(1, 'acct', 'INBOX', 's', 'a@example.com', 'c', "
            "'2026-10-01T10:00:00+00:00')"
        )
        for name in (
            "Village manuscript v2.docx",
            "village-photos.zip",
            "Foulds review.docx",
        ):
            conn.execute(
                "INSERT INTO attachments (email_rowid, filename, mime_type, "
                "file_size) VALUES (1, ?, 'application/octet-stream', 1)",
                (name,),
            )
        conn.commit()
        yield conn
        conn.close()

    @staticmethod
    def _names(conn, query: str) -> set[str]:
        return {r["filename"] for r in search_attachments(conn, query)}

    def test_terms_match_in_any_order(self, conn):
        assert self._names(conn, "docx village") == {
            "Village manuscript v2.docx"
        }

    def test_every_term_is_required(self, conn):
        assert self._names(conn, "village spreadsheet") == set()

    def test_one_term_is_a_substring_match(self, conn):
        assert self._names(conn, "village") == {
            "Village manuscript v2.docx",
            "village-photos.zip",
        }


def test_modules_loaded_on_first_use_are_loaded_at_import():
    assert "_strptime" in sys.modules
    assert "concurrent.futures.thread" in sys.modules
