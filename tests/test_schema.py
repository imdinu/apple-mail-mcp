"""Tests for SQLite schema and database initialization."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from apple_mail_mcp.index.schema import (
    INSERT_EMAIL_SQL,
    SCHEMA_VERSION,
    _run_migrations,
    email_to_row,
    init_database,
    insert_attachments,
    migrate_database,
    optimize_fts_index,
    rebuild_fts_index,
    repair_fts_index,
)


class TestSchemaSQL:
    """Tests for schema SQL generation."""

    @pytest.mark.parametrize(
        "table", ["emails", "emails_fts", "sync_state", "attachments"]
    )
    def test_schema_creates_required_tables(
        self, temp_db: sqlite3.Connection, table
    ):
        """Schema creates all required tables."""
        cursor = temp_db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        )
        assert cursor.fetchone() is not None

    def test_schema_creates_triggers(self, temp_db: sqlite3.Connection):
        cursor = temp_db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )
        triggers = {row[0] for row in cursor}
        assert "emails_ai" in triggers  # After insert
        assert "emails_ad" in triggers  # After delete
        assert "emails_au" in triggers  # After update


class TestCompositeKeyConstraint:
    """Tests for composite unique constraint on emails."""

    def test_allows_same_message_id_different_mailbox(
        self, temp_db: sqlite3.Connection
    ):
        """Same message_id is allowed in different mailboxes."""
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject)
               VALUES (1, 'acc', 'INBOX', 'Test 1')"""
        )
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject)
               VALUES (1, 'acc', 'Archive', 'Test 2')"""
        )
        temp_db.commit()

        cursor = temp_db.execute(
            "SELECT COUNT(*) FROM emails WHERE message_id = 1"
        )
        assert cursor.fetchone()[0] == 2

    def test_rejects_duplicate_composite_key(self, temp_db: sqlite3.Connection):
        """Same (account, mailbox, message_id) should fail."""
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject)
               VALUES (1, 'acc', 'INBOX', 'Original')"""
        )

        with pytest.raises(sqlite3.IntegrityError):
            temp_db.execute(
                """INSERT INTO emails
                   (message_id, account, mailbox, subject)
                   VALUES (1, 'acc', 'INBOX', 'Duplicate')"""
            )


class TestFtsTriggers:
    """Tests for FTS sync triggers."""

    def test_insert_trigger_syncs_to_fts(self, temp_db: sqlite3.Connection):
        """Insert into emails should auto-insert into emails_fts."""
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, content)
               VALUES (1, 'acc', 'INBOX', 'Test', 'searchable')"""
        )
        temp_db.commit()

        # Search should find it
        cursor = temp_db.execute(
            "SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'searchable'"
        )
        result = cursor.fetchone()
        assert result is not None

    def test_delete_trigger_removes_from_fts(self, temp_db: sqlite3.Connection):
        """Delete from emails should remove from emails_fts."""
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, content)
               VALUES (1, 'acc', 'INBOX', 'Test', 'uniqueword987')"""
        )
        temp_db.commit()

        # Verify it's searchable
        cursor = temp_db.execute(
            "SELECT rowid FROM emails_fts "
            "WHERE emails_fts MATCH 'uniqueword987'"
        )
        assert cursor.fetchone() is not None

        # Delete
        temp_db.execute(
            "DELETE FROM emails WHERE message_id = 1 AND account = 'acc'"
        )
        temp_db.commit()

        # Should no longer be searchable
        cursor = temp_db.execute(
            "SELECT rowid FROM emails_fts "
            "WHERE emails_fts MATCH 'uniqueword987'"
        )
        assert cursor.fetchone() is None

    def test_update_trigger_reindexes(self, temp_db: sqlite3.Connection):
        """Update should re-index the content."""
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject, content)
               VALUES (1, 'acc', 'INBOX', 'Orig', 'oldword123')"""
        )
        temp_db.commit()

        # Update content
        temp_db.execute(
            """UPDATE emails SET content = 'newword456'
               WHERE message_id = 1 AND account = 'acc'"""
        )
        temp_db.commit()

        # Old content should not be findable
        cursor = temp_db.execute(
            "SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'oldword123'"
        )
        assert cursor.fetchone() is None

        # New content should be findable
        cursor = temp_db.execute(
            "SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'newword456'"
        )
        assert cursor.fetchone() is not None


def _fts_doc_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM emails_fts_docsize").fetchone()[0]


def _fts_integrity_check(conn: sqlite3.Connection) -> None:
    """Raises sqlite3.DatabaseError if emails_fts disagrees with emails."""
    conn.execute(
        "INSERT INTO emails_fts(emails_fts, rank) VALUES('integrity-check', 1)"
    )


def _upsert(conn: sqlite3.Connection, content: str) -> None:
    """Index message 1 the way the watcher and sync do."""
    email = {
        "id": 1,
        "subject": "Subject",
        "sender": "a@example.com",
        "content": content,
    }
    conn.execute(INSERT_EMAIL_SQL, email_to_row(email, "acc", "INBOX"))
    conn.commit()


class TestReplaceKeepsFtsInStep:
    """INSERT OR REPLACE must not strand the replaced row's tokens.

    The watcher re-indexes a message whenever Mail rewrites its .emlx
    (every read/flag change), through INSERT_EMAIL_SQL. SQLite only
    fires the DELETE trigger for the replaced row when
    recursive_triggers is on.
    """

    def test_reindex_removes_old_tokens(self, temp_db: sqlite3.Connection):
        _upsert(temp_db, "oldword123")
        _upsert(temp_db, "newword456")

        old = temp_db.execute(
            "SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'oldword123'"
        ).fetchall()
        new = temp_db.execute(
            "SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'newword456'"
        ).fetchall()
        assert old == []
        assert len(new) == 1

    def test_reindex_leaves_one_fts_entry_per_email(
        self, temp_db: sqlite3.Connection
    ):
        for content in ("one", "two", "three"):
            _upsert(temp_db, content)

        assert _fts_doc_count(temp_db) == 1
        _fts_integrity_check(temp_db)

    def test_file_connections_enable_recursive_triggers(
        self, temp_db_path: Path
    ):
        conn = init_database(temp_db_path)
        try:
            assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
        finally:
            conn.close()


class TestRepairFtsIndex:
    """Indexes written before the pragma carry stale entries."""

    @pytest.fixture
    def drifted_db(self, temp_db: sqlite3.Connection) -> sqlite3.Connection:
        temp_db.execute("PRAGMA recursive_triggers=OFF")
        _upsert(temp_db, "oldword123")
        _upsert(temp_db, "newword456")
        temp_db.execute("PRAGMA recursive_triggers=ON")
        assert _fts_doc_count(temp_db) == 2  # the pre-fix state
        return temp_db

    def test_rebuilds_a_drifted_index(self, drifted_db: sqlite3.Connection):
        assert repair_fts_index(drifted_db) is True

        assert _fts_doc_count(drifted_db) == 1
        _fts_integrity_check(drifted_db)
        hits = drifted_db.execute(
            "SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'newword456'"
        ).fetchall()
        assert len(hits) == 1

    def test_leaves_a_consistent_index_alone(
        self, populated_db: sqlite3.Connection
    ):
        assert repair_fts_index(populated_db) is False

    def test_second_call_is_a_no_op(self, drifted_db: sqlite3.Connection):
        repair_fts_index(drifted_db)
        assert repair_fts_index(drifted_db) is False


class TestInitDatabase:
    """Tests for database initialization."""

    def test_creates_database_file(self, temp_db_path: Path):
        conn = init_database(temp_db_path)
        assert temp_db_path.exists()
        conn.close()

    def test_creates_parent_directories(self, tmp_path: Path):
        deep_path = tmp_path / "a" / "b" / "c" / "index.db"
        conn = init_database(deep_path)
        assert deep_path.exists()
        conn.close()

    def test_sets_wal_mode(self, temp_db_path: Path):
        conn = init_database(temp_db_path)
        cursor = conn.execute("PRAGMA journal_mode")
        mode = cursor.fetchone()[0]
        assert mode.lower() == "wal"
        conn.close()

    def test_stores_schema_version(self, temp_db_path: Path):
        conn = init_database(temp_db_path)
        cursor = conn.execute("SELECT version FROM schema_version")
        version = cursor.fetchone()[0]
        assert version == SCHEMA_VERSION
        conn.close()

    def test_sets_secure_permissions(self, tmp_path: Path):
        """New database files should have 0600 permissions (owner only)."""
        db_path = tmp_path / "secure_test.db"
        conn = init_database(db_path)
        conn.close()

        # Check file permissions
        mode = os.stat(db_path).st_mode
        # Extract just the permission bits (last 9 bits)
        perms = stat.S_IMODE(mode)
        # Should be 0600 (owner read/write only)
        assert perms == 0o600, f"Expected 0600, got {oct(perms)}"


class TestForeignKeys:
    """Tests for foreign key enforcement."""

    def test_foreign_keys_pragma_enabled(self, temp_db: sqlite3.Connection):
        """PRAGMA foreign_keys should be ON for CASCADE support."""
        cursor = temp_db.execute("PRAGMA foreign_keys")
        assert cursor.fetchone()[0] == 1

    def test_cascade_deletes_attachments(self, temp_db: sqlite3.Connection):
        """Deleting an email should cascade-delete its attachments."""
        temp_db.execute(
            """INSERT INTO emails
               (message_id, account, mailbox, subject)
               VALUES (1, 'acc', 'INBOX', 'With attachment')"""
        )
        rowid = temp_db.execute("SELECT last_insert_rowid()").fetchone()[0]
        temp_db.execute(
            "INSERT INTO attachments (email_rowid, filename) VALUES (?, ?)",
            (rowid, "doc.pdf"),
        )
        temp_db.commit()

        # Verify attachment exists
        count = temp_db.execute("SELECT COUNT(*) FROM attachments").fetchone()
        assert count[0] == 1

        # Delete the email — attachment should cascade
        temp_db.execute(
            "DELETE FROM emails WHERE message_id = 1 AND account = 'acc'"
        )
        temp_db.commit()

        count = temp_db.execute("SELECT COUNT(*) FROM attachments").fetchone()
        assert count[0] == 0


class TestFtsOperations:
    """Tests for FTS maintenance operations."""

    def test_rebuild_fts_index(self, populated_db: sqlite3.Connection):
        # Should not raise
        rebuild_fts_index(populated_db)

        # Search should still work
        cursor = populated_db.execute(
            "SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'meeting'"
        )
        assert cursor.fetchone() is not None

    def test_optimize_fts_index(self, populated_db: sqlite3.Connection):
        # Should not raise
        optimize_fts_index(populated_db)


class TestUpgradeFromV3:
    """A v3 index (no attachment support) upgrades to the current schema."""

    @pytest.fixture
    def v3_db(self):
        """Create a v3 database (before attachment support)."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row

        # Build a v3 schema (emails without attachment_count,
        # no attachments table)
        conn.executescript("""
            CREATE TABLE schema_version (
                version INTEGER PRIMARY KEY
            );
            CREATE TABLE emails (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                account TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                subject TEXT,
                sender TEXT,
                content TEXT,
                date_received TEXT,
                emlx_path TEXT,
                indexed_at TEXT DEFAULT (datetime('now')),
                UNIQUE(account, mailbox, message_id)
            );
            CREATE TABLE sync_state (
                account TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                last_sync TEXT,
                message_count INTEGER DEFAULT 0,
                PRIMARY KEY(account, mailbox)
            );
        """)
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (3,))
        # Insert a sample email (v3 format, no attachment_count)
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject, emlx_path) "
            "VALUES (1, 'acc', 'INBOX', 'Old email', '/path.emlx')"
        )
        conn.commit()
        yield conn
        conn.close()

    def test_migration_adds_attachment_count_column(self, v3_db):
        _run_migrations(v3_db, 3, SCHEMA_VERSION)

        # attachment_count should exist and default to 0. Checked on a
        # fresh row: the v6 step clears pre-existing ones (#105).
        v3_db.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (2, 'acc', 'INBOX')"
        )
        cursor = v3_db.execute(
            "SELECT attachment_count FROM emails WHERE message_id = 2"
        )
        assert cursor.fetchone()[0] == 0

    def test_migration_creates_attachments_table(self, v3_db):
        _run_migrations(v3_db, 3, SCHEMA_VERSION)

        cursor = v3_db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='attachments'"
        )
        assert cursor.fetchone() is not None

    def test_migration_updates_version(self, v3_db):
        _run_migrations(v3_db, 3, SCHEMA_VERSION)

        cursor = v3_db.execute("SELECT version FROM schema_version")
        assert cursor.fetchone()[0] == SCHEMA_VERSION


class TestUpgradeFromV4:
    """A v4 index (no failed_index_jobs table, #58) upgrades to the
    current schema."""

    @pytest.fixture
    def v4_db(self):
        """Create a v4 database (before DLQ support)."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE schema_version (
                version INTEGER PRIMARY KEY
            );
            CREATE TABLE emails (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                account TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                subject TEXT,
                sender TEXT,
                content TEXT,
                date_received TEXT,
                emlx_path TEXT,
                attachment_count INTEGER DEFAULT 0,
                indexed_at TEXT DEFAULT (datetime('now')),
                UNIQUE(account, mailbox, message_id)
            );
            CREATE TABLE attachments (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                email_rowid INTEGER NOT NULL
                    REFERENCES emails(rowid) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                mime_type TEXT,
                file_size INTEGER,
                content_id TEXT
            );
            CREATE TABLE sync_state (
                account TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                last_sync TEXT,
                message_count INTEGER DEFAULT 0,
                PRIMARY KEY(account, mailbox)
            );
        """)
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (4,))
        conn.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject) "
            "VALUES (1, 'acc', 'INBOX', 'Pre-existing email')"
        )
        conn.commit()
        yield conn
        conn.close()

    def test_migration_creates_failed_jobs_table(self, v4_db):
        _run_migrations(v4_db, 4, SCHEMA_VERSION)

        cursor = v4_db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='failed_index_jobs'"
        )
        assert cursor.fetchone() is not None

    def test_migration_creates_failed_jobs_index(self, v4_db):
        _run_migrations(v4_db, 4, SCHEMA_VERSION)

        cursor = v4_db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND name='idx_failed_jobs_mailbox'"
        )
        assert cursor.fetchone() is not None

    def test_migration_clears_rows_for_reindex(self, v4_db):
        # Rows from any older schema carry collapsed mailbox names and
        # are cleared for a full-path re-index (#105).
        _run_migrations(v4_db, 4, SCHEMA_VERSION)

        cursor = v4_db.execute("SELECT COUNT(*) FROM emails")
        assert cursor.fetchone()[0] == 0

    def test_migration_updates_version(self, v4_db):
        _run_migrations(v4_db, 4, SCHEMA_VERSION)

        cursor = v4_db.execute("SELECT version FROM schema_version")
        assert cursor.fetchone()[0] == SCHEMA_VERSION


class TestMigrationV5ToV6:
    """v5→v6 clears rows indexed with collapsed mailbox names (#105)."""

    @pytest.fixture
    def v5_db_path(self, tmp_path: Path) -> Path:
        """A v5 index file whose rows carry the old collapsed names."""
        path = tmp_path / "v5.db"
        conn = init_database(path)
        conn.execute("UPDATE schema_version SET version = 5")
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject) "
            "VALUES (1, 'acc', 'Ablage', 'Collapsed nested mail')"
        )
        conn.execute(
            "INSERT INTO attachments (email_rowid, filename) "
            "VALUES (last_insert_rowid(), 'a.pdf')"
        )
        conn.execute(
            "INSERT INTO sync_state (account, mailbox) VALUES ('acc', 'Ablage')"
        )
        conn.execute(
            "INSERT INTO failed_index_jobs "
            "(emlx_path, account, mailbox, error_type, error_message) "
            "VALUES ('/x.emlx', 'acc', 'Ablage', 'E', 'm')"
        )
        conn.commit()
        conn.close()
        return path

    def _count(self, conn, table: str) -> int:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_opening_without_migrate_leaves_the_index_alone(
        self, v5_db_path: Path
    ):
        """A process that will not refill the index must not clear it."""
        conn = init_database(v5_db_path, migrate=False)

        assert self._count(conn, "emails") == 1
        assert self._count(conn, "attachments") == 1
        version = conn.execute("SELECT version FROM schema_version").fetchone()
        assert version[0] == 5
        conn.close()

    def test_migrate_database_upgrades_an_open_index(self, v5_db_path: Path):
        conn = init_database(v5_db_path, migrate=False)

        assert migrate_database(conn) is True
        assert self._count(conn, "emails") == 0
        version = conn.execute("SELECT version FROM schema_version").fetchone()
        assert version[0] == SCHEMA_VERSION
        assert migrate_database(conn) is False
        conn.close()

    def test_index_without_a_version_row_upgrades(self, v5_db_path: Path):
        """An empty schema_version table reads as version 0; the
        upgrade must still end at the current version, every start."""
        conn = init_database(v5_db_path, migrate=False)
        conn.execute("DELETE FROM schema_version")
        conn.commit()
        conn.close()

        for _ in range(2):
            conn = init_database(v5_db_path)
            rows = conn.execute("SELECT version FROM schema_version").fetchall()
            assert [r[0] for r in rows] == [SCHEMA_VERSION]
            assert self._count(conn, "emails") == 0
            conn.close()

    def test_opening_v5_index_clears_indexed_rows(self, v5_db_path: Path):
        conn = init_database(v5_db_path)

        assert self._count(conn, "emails") == 0
        assert self._count(conn, "attachments") == 0
        assert self._count(conn, "sync_state") == 0
        assert self._count(conn, "failed_index_jobs") == 0
        # FTS shadow content went with the rows (AFTER DELETE trigger)
        hits = conn.execute(
            "SELECT COUNT(*) FROM emails_fts WHERE emails_fts MATCH 'Collapsed'"
        ).fetchone()[0]
        assert hits == 0
        conn.close()

    def test_updates_version(self, v5_db_path: Path):
        conn = init_database(v5_db_path)
        version = conn.execute("SELECT version FROM schema_version").fetchone()
        assert version[0] == SCHEMA_VERSION == 6
        conn.close()

    def test_runs_once(self, v5_db_path: Path):
        """Rows synced after the upgrade survive the next open."""
        init_database(v5_db_path).close()
        conn = init_database(v5_db_path)
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'acc', 'Ablage/Nebenkosten')"
        )
        conn.commit()
        conn.close()

        conn = init_database(v5_db_path)
        assert self._count(conn, "emails") == 1
        conn.close()

    def test_schema_still_usable(self, v5_db_path: Path):
        conn = init_database(v5_db_path)
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox, subject) "
            "VALUES (2, 'acc', 'Ablage/Nebenkosten', 'Fresh row')"
        )
        hits = conn.execute(
            "SELECT COUNT(*) FROM emails_fts WHERE emails_fts MATCH 'Fresh'"
        ).fetchone()[0]
        assert hits == 1
        conn.close()


class TestMigrationConcurrency:
    """Every process migrates on open, index writer or not (#107 review).
    The migration must be atomic and must re-check the version under
    the write lock, or a reader that saw v5 first wipes the rows a
    writer has already re-indexed under v6."""

    def _v5(self, tmp_path: Path) -> Path:
        path = tmp_path / "v5.db"
        conn = init_database(path)
        conn.execute("UPDATE schema_version SET version = 5")
        conn.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'acc', 'Ablage')"
        )
        conn.commit()
        conn.close()
        return path

    def test_stale_version_read_does_not_rerun_migration(
        self, tmp_path: Path, monkeypatch
    ):
        from apple_mail_mcp.index import schema

        path = self._v5(tmp_path)

        # Reader B checks the version first and still sees 5 ...
        reader = schema.create_connection(path)
        assert schema._schema_version(reader) == 5

        # ... writer A migrates and re-indexes meanwhile ...
        writer = init_database(path)
        writer.execute(
            "INSERT INTO emails (message_id, account, mailbox) "
            "VALUES (1, 'acc', 'Ablage/Nebenkosten')"
        )
        writer.commit()

        # ... then B proceeds on its stale read.
        schema._migrate_if_needed(reader, stale_version=5)

        rows = writer.execute("SELECT mailbox FROM emails").fetchall()
        assert [r[0] for r in rows] == ["Ablage/Nebenkosten"]
        reader.close()
        writer.close()

    def test_failed_migration_leaves_v5_intact(
        self, tmp_path: Path, monkeypatch
    ):
        from apple_mail_mcp.index import schema

        path = self._v5(tmp_path)

        def boom():
            raise RuntimeError("crash mid-migration")

        monkeypatch.setattr(schema, "get_schema_sql", boom)
        with pytest.raises(RuntimeError):
            init_database(path)
        monkeypatch.undo()

        conn = sqlite3.connect(path)
        assert (
            conn.execute("SELECT version FROM schema_version").fetchone()[0]
            == 5
        )
        assert conn.execute("SELECT mailbox FROM emails").fetchall() == [
            ("Ablage",)
        ]
        conn.close()


class TestInsertAttachments:
    """Tests for the shared insert_attachments() helper."""

    def test_insert_attachments_inserts_rows(self, temp_db: sqlite3.Connection):
        """insert_attachments creates attachment rows."""
        from types import SimpleNamespace

        # Create parent email
        temp_db.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject) "
            "VALUES (1, 'acc', 'INBOX', 'Test')"
        )
        rowid = temp_db.execute("SELECT last_insert_rowid()").fetchone()[0]

        atts = [
            SimpleNamespace(
                filename="a.pdf",
                mime_type="application/pdf",
                file_size=100,
                content_id=None,
            ),
            SimpleNamespace(
                filename="b.png",
                mime_type="image/png",
                file_size=200,
                content_id="cid1",
            ),
        ]

        insert_attachments(temp_db, rowid, atts)
        temp_db.commit()

        cursor = temp_db.execute(
            "SELECT filename, file_size FROM attachments "
            "WHERE email_rowid = ? ORDER BY filename",
            (rowid,),
        )
        rows = cursor.fetchall()
        assert len(rows) == 2
        assert rows[0]["filename"] == "a.pdf"
        assert rows[1]["filename"] == "b.png"

    def test_insert_attachments_empty_list(self, temp_db: sqlite3.Connection):
        """insert_attachments with empty list is a no-op."""
        temp_db.execute(
            "INSERT INTO emails "
            "(message_id, account, mailbox, subject) "
            "VALUES (1, 'acc', 'INBOX', 'Test')"
        )
        rowid = temp_db.execute("SELECT last_insert_rowid()").fetchone()[0]

        insert_attachments(temp_db, rowid, [])
        temp_db.commit()

        count = temp_db.execute("SELECT COUNT(*) FROM attachments").fetchone()[
            0
        ]
        assert count == 0


class TestConcurrentWrites:
    """Two connections writing the same file-backed DB must resolve
    contention within busy_timeout, not raise 'database is locked'.

    The shared conftest fixtures use :memory:, which never locks —
    this is the only test exercising real-file lock behavior (#98).
    """

    ROWS_PER_WRITER = 200

    def test_two_writer_threads_no_lock_errors(self, tmp_path: Path):
        import threading

        from apple_mail_mcp.index.schema import (
            INSERT_EMAIL_SQL,
            create_connection,
        )

        db_path = tmp_path / "concurrent.db"
        init_database(db_path).close()

        errors: list[Exception] = []

        def writer(worker: int) -> None:
            conn = create_connection(db_path)
            try:
                for i in range(self.ROWS_PER_WRITER):
                    conn.execute(
                        INSERT_EMAIL_SQL,
                        (
                            worker * 100_000 + i,
                            f"acct-{worker}",
                            "INBOX",
                            f"subject {i}",
                            "sender@example.com",
                            "body text",
                            "2026-01-01 00:00:00",
                            f"/fake/{worker}/{i}.emlx",
                            0,
                        ),
                    )
                    # Commit in small batches to force lock handoffs
                    if i % 20 == 0:
                        conn.commit()
                conn.commit()
            except Exception as e:
                errors.append(e)
            finally:
                conn.close()

        threads = [threading.Thread(target=writer, args=(w,)) for w in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []

        conn = create_connection(db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        finally:
            conn.close()
        assert count == 2 * self.ROWS_PER_WRITER
