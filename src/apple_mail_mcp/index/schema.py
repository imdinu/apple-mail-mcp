"""SQLite schema for FTS5 email search index.

The schema uses:
- emails: Base table storing email content and metadata
- emails_fts: FTS5 virtual table for full-text search with external content
- sync_state: Tracks sync progress per mailbox

IMPORTANT: Message IDs from .emlx filenames are only unique within a mailbox,
NOT globally. We use (account, mailbox, message_id) as the unique constraint.
"""

import logging
import os
import sqlite3
from pathlib import Path

from .mailbox_resolver import register_sql_functions

logger = logging.getLogger(__name__)

# Current schema version for migrations
SCHEMA_VERSION = 6  # Bumped to re-index full nested mailbox paths (#105)

# Default PRAGMAs for all connections (centralized to avoid drift)
DEFAULT_PRAGMAS = {
    "journal_mode": "WAL",  # Better concurrent read performance
    "synchronous": "NORMAL",  # Good balance of safety and speed
    "busy_timeout": 5000,  # Wait up to 5s for locks
    "foreign_keys": "ON",  # Required for ON DELETE CASCADE
    # INSERT OR REPLACE removes the conflicting row without firing its
    # DELETE trigger unless this is on. emails_fts is an external-content
    # table kept in step only by those triggers, so every re-index of an
    # existing message would otherwise leave its old tokens behind.
    # Side effect: a trigger that writes back to `emails` would recurse.
    "recursive_triggers": "ON",
}

# Centralized SQL for email insertion (used by manager, sync, watcher)
# Uses INSERT OR REPLACE for idempotent upserts on composite key
INSERT_EMAIL_SQL = """INSERT OR REPLACE INTO emails
    (message_id, account, mailbox, subject, sender, content, date_received,
     emlx_path, attachment_count)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"""

# SQL for inserting attachment metadata
INSERT_ATTACHMENT_SQL = """INSERT INTO attachments
    (email_rowid, filename, mime_type, file_size, content_id)
    VALUES (?, ?, ?, ?, ?)"""

# SQL for the failed_index_jobs (DLQ) upsert. Used by manager, watcher,
# and sync — all paths that call parse_emlx and need to record failures.
RECORD_PARSE_FAILURE_SQL = """INSERT INTO failed_index_jobs
    (emlx_path, account, mailbox, error_type, error_message)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(emlx_path) DO UPDATE SET
        error_type = excluded.error_type,
        error_message = excluded.error_message,
        last_seen = datetime('now'),
        attempt_count = attempt_count + 1"""

CLEAR_PARSE_FAILURE_SQL = "DELETE FROM failed_index_jobs WHERE emlx_path = ?"


def parse_failure_row(
    emlx_path: str,
    account: str,
    mailbox: str,
    error: BaseException,
) -> tuple[str, str, str, str, str]:
    """Build the parameter tuple for `RECORD_PARSE_FAILURE_SQL`.

    Truncates `str(error)` to 500 characters to bound DB size.
    Used by both IndexManager (sync DB conn) and the watcher (its own
    thread-local conn).
    """
    return (
        emlx_path,
        account,
        mailbox,
        type(error).__name__,
        str(error)[:500],
    )


def insert_attachments(
    conn: sqlite3.Connection,
    email_rowid: int,
    attachments: list,
) -> None:
    """Insert attachment metadata rows for an email.

    Centralizes the attachment insertion pattern used by manager.py,
    sync.py, and watcher.py to avoid 3x duplication.

    Args:
        conn: Database connection
        email_rowid: The rowid of the parent email in the emails table
        attachments: List of AttachmentInfo (or duck-typed objects with
            filename, mime_type, file_size, content_id attributes)
    """
    for att in attachments:
        conn.execute(
            INSERT_ATTACHMENT_SQL,
            (
                email_rowid,
                att.filename,
                att.mime_type,
                att.file_size,
                att.content_id,
            ),
        )


def email_to_row(
    email: dict,
    account: str,
    mailbox: str,
    emlx_path: str | None = None,
    attachment_count: int = 0,
) -> tuple[int, str, str, str, str, str, str, str | None, int]:
    """
    Convert an email dict to a database row tuple.

    Centralizes field extraction to ensure consistency across:
    - manager.py (disk indexing)
    - sync.py (disk-based sync)
    - watcher.py (real-time file watching)

    Args:
        email: Email dict with id, subject, sender, content, date_received
        account: Account name/identifier
        mailbox: Mailbox name
        emlx_path: Path to the .emlx file on disk (for disk-first sync)
        attachment_count: Number of attachments in the email

    Returns:
        Tuple matching INSERT_EMAIL_SQL parameter order
    """
    return (
        email["id"],
        account,
        mailbox,
        email.get("subject", ""),
        email.get("sender", ""),
        email.get("content", ""),
        email.get("date_received", ""),
        emlx_path,
        attachment_count,
    )


def create_connection(db_path: Path) -> sqlite3.Connection:
    """
    Create a database connection with standard configuration.

    This factory ensures consistent PRAGMA settings across all connection
    points (IndexManager, file watcher, etc.) to prevent configuration drift.

    Args:
        db_path: Path to the SQLite database file

    Returns:
        Configured connection with WAL mode, busy timeout, and Row factory
    """
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row

    # Apply standard PRAGMAs
    for pragma, value in DEFAULT_PRAGMAS.items():
        conn.execute(f"PRAGMA {pragma}={value}")

    register_sql_functions(conn)

    return conn


# Message directories as the last sync left them (#84). A directory's
# modification time moves when a file is added to it, removed from it
# or renamed in it, so a sync lists only the directories whose time has
# moved and takes the rest from the index. ``indexed`` is how many rows
# the index held for the directory at that moment: a different count
# later means the two have drifted and the directory is listed again.
# The row with an empty path keeps the per-mailbox cap the sync ran
# with.
DISK_DIRS_SQL = """
CREATE TABLE IF NOT EXISTS disk_dirs (
    path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    indexed INTEGER NOT NULL
) WITHOUT ROWID;
"""


def get_schema_sql() -> str:
    """Return the complete schema creation SQL."""
    return _SCHEMA_SQL + DISK_DIRS_SQL


_SCHEMA_SQL = """
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

-- Email content cache
-- Note: rowid is auto-generated for FTS5 content_rowid compatibility
-- message_id is the Mail.app ID (from .emlx filename), unique per mailbox only
CREATE TABLE IF NOT EXISTS emails (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL,     -- Mail.app ID (per-mailbox only)
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    subject TEXT,
    sender TEXT,
    content TEXT,                    -- Body text
    date_received TEXT,
    emlx_path TEXT,                  -- Path to .emlx file (for disk-first sync)
    attachment_count INTEGER DEFAULT 0,
    indexed_at TEXT DEFAULT (datetime('now')),
    UNIQUE(account, mailbox, message_id)  -- Composite uniqueness
);

-- Indexes for efficient queries
CREATE INDEX IF NOT EXISTS idx_emails_account_mailbox
    ON emails(account, mailbox);
CREATE INDEX IF NOT EXISTS idx_emails_date
    ON emails(date_received DESC);
CREATE INDEX IF NOT EXISTS idx_emails_message_id
    ON emails(message_id);
CREATE INDEX IF NOT EXISTS idx_emails_path
    ON emails(emlx_path);

-- FTS5 index (external content - shares storage with emails table)
-- Uses porter stemmer for English + unicode61 for international text
CREATE VIRTUAL TABLE IF NOT EXISTS emails_fts USING fts5(
    subject,
    sender,
    content,
    content='emails',
    content_rowid='rowid',
    tokenize='porter unicode61'
);

-- Triggers to keep FTS index in sync with emails table
CREATE TRIGGER IF NOT EXISTS emails_ai AFTER INSERT ON emails BEGIN
    INSERT INTO emails_fts(rowid, subject, sender, content)
    VALUES (new.rowid, new.subject, new.sender, new.content);
END;

CREATE TRIGGER IF NOT EXISTS emails_ad AFTER DELETE ON emails BEGIN
    INSERT INTO emails_fts(emails_fts, rowid, subject, sender, content)
    VALUES('delete', old.rowid, old.subject, old.sender, old.content);
END;

CREATE TRIGGER IF NOT EXISTS emails_au AFTER UPDATE ON emails BEGIN
    INSERT INTO emails_fts(emails_fts, rowid, subject, sender, content)
    VALUES('delete', old.rowid, old.subject, old.sender, old.content);
    INSERT INTO emails_fts(rowid, subject, sender, content)
    VALUES (new.rowid, new.subject, new.sender, new.content);
END;

-- Attachment metadata (one-to-many from emails)
CREATE TABLE IF NOT EXISTS attachments (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    email_rowid INTEGER NOT NULL REFERENCES emails(rowid) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    mime_type TEXT,
    file_size INTEGER,
    content_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_attachments_email
    ON attachments(email_rowid);
CREATE INDEX IF NOT EXISTS idx_attachments_filename
    ON attachments(filename);

-- Sync state tracking per mailbox
CREATE TABLE IF NOT EXISTS sync_state (
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    last_sync TEXT,
    message_count INTEGER DEFAULT 0,
    PRIMARY KEY(account, mailbox)
);

-- Dead letter queue for .emlx files that failed to parse.
-- Populated by the watcher and disk-sync paths so operators can audit
-- which messages are missing from the index. Cleared automatically
-- when a previously failing path parses successfully.
CREATE TABLE IF NOT EXISTS failed_index_jobs (
    emlx_path TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    first_seen TEXT DEFAULT (datetime('now')),
    last_seen TEXT DEFAULT (datetime('now')),
    attempt_count INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_failed_jobs_mailbox
    ON failed_index_jobs(account, mailbox);
"""


def init_database(db_path: Path, migrate: bool = True) -> sqlite3.Connection:
    """
    Initialize the database with schema, creating parent directories if needed.

    Args:
        db_path: Path to the SQLite database file
        migrate: Bring an index with an older schema up to date. The
            upgrade clears the index, so a caller that will not refill
            it passes False and gets the index as it is; the process
            that syncs calls :func:`migrate_database` first.

    Returns:
        Open database connection with check_same_thread=False for thread safety

    Security:
        Sets file permissions to 0600 (owner read/write only) on new databases
        to protect sensitive email content from other users on shared systems.
    """
    # Ensure parent directory exists with secure permissions
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Track if this is a new database for permission setting
    is_new_db = not db_path.exists()

    # Create connection with standard configuration
    conn = create_connection(db_path)

    # Set secure file permissions on new databases (owner read/write only)
    # Must be done after sqlite3.connect() creates the file
    if is_new_db:
        try:
            os.chmod(db_path, 0o600)
            logger.debug("Set secure permissions (0600) on %s", db_path)
        except OSError as e:
            logger.warning(
                "Could not set secure permissions on %s: %s", db_path, e
            )

    # Lock-free fast path: an up-to-date index needs no write lock.
    version = _schema_version(conn)
    if version is None or (migrate and version < SCHEMA_VERSION):
        _migrate_if_needed(conn, stale_version=version, migrate=migrate)
    elif version < SCHEMA_VERSION:
        logger.info(
            "Index is at schema %d; the next sync upgrades it to %d",
            version,
            SCHEMA_VERSION,
        )

    return conn


def migrate_database(conn: sqlite3.Connection) -> bool:
    """Bring an open index up to the current schema.

    Called by the process that is about to read the Mail store, once
    it knows it can: the upgrade clears the index, and only that
    process fills it again.

    Returns:
        True if the schema was upgraded, False if it was current.
    """
    version = _schema_version(conn)
    if version is not None and version >= SCHEMA_VERSION:
        return False
    _migrate_if_needed(conn, stale_version=version)
    return True


def _schema_version(conn: sqlite3.Connection) -> int | None:
    """Stored schema version; None for a database without a schema."""
    cursor = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='schema_version'"
    )
    if cursor.fetchone() is None:
        return None
    row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    return row[0] if row else 0


def _migrate_if_needed(
    conn: sqlite3.Connection,
    stale_version: int | None,
    migrate: bool = True,
) -> None:
    """Create or migrate the schema atomically under the write lock.

    ``stale_version`` was read without a lock and may be outdated by
    the time the lock is held: re-read it, or a process that saw the
    old version first would replay the upgrade over rows another one
    has already re-indexed. Whoever comes first does the work; everyone
    else waits on busy_timeout (the step takes well under a second) and
    then finds nothing to do.

    With ``migrate`` False only a missing schema is created; an older
    one is left for the process that syncs.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = _schema_version(conn)
        if version is None:
            logger.info(
                "Creating fresh database schema (version %d)", SCHEMA_VERSION
            )
            _execute_script(conn, get_schema_sql())
            conn.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (SCHEMA_VERSION,),
            )
        elif version < SCHEMA_VERSION and migrate:
            logger.info(
                "Migrating database from version %d to %d",
                version,
                SCHEMA_VERSION,
            )
            _run_migrations(conn, version, SCHEMA_VERSION)
        elif stale_version is not None and version >= SCHEMA_VERSION:
            logger.debug(
                "Schema already migrated to %d by another process", version
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _execute_script(conn: sqlite3.Connection, script: str) -> None:
    """Run a multi-statement script inside the current transaction.

    ``executescript()`` would COMMIT first, which splits a migration
    into separately committed halves — a crash between DROP and CREATE
    then leaves an index without tables.
    """
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        # A last statement without ";" still runs (truly incomplete
        # SQL raises) instead of silently dropping out of a migration.
        conn.execute(statement)


def _run_migrations(
    conn: sqlite3.Connection, from_version: int, to_version: int
) -> None:
    """
    Run schema migrations.

    Args:
        conn: Database connection
        from_version: Current schema version
        to_version: Target schema version
    """
    if from_version < 6:
        # Mailbox values are full paths ("Ablage/Nebenkosten", #105).
        # Rows from an older schema collapsed nested mailboxes onto
        # their outermost parent, which yields silently wrong search
        # results rather than visibly stale ones. Clear them; the sync
        # that follows repopulates from disk. sync_state and the DLQ
        # carry the same collapsed names. Every older schema takes this
        # one step: its tables are dropped whole, so there is nothing
        # for per-version column changes to preserve.
        logger.info("Migrating schema v5→v6: clearing rows for re-index")
        # Drop and recreate rather than DELETE: the per-row FTS delete
        # trigger takes seconds on a large index, a drop ~0.1s.
        _execute_script(
            conn,
            """
            DROP TABLE IF EXISTS attachments;
            DROP TABLE IF EXISTS emails_fts;
            DROP TABLE IF EXISTS emails;
            DROP TABLE IF EXISTS sync_state;
            DROP TABLE IF EXISTS failed_index_jobs;
            DROP TABLE IF EXISTS disk_dirs;
        """,
        )
        _execute_script(conn, get_schema_sql())
        # An index older than v2, or one whose version row went
        # missing, has no row for the UPDATE below to change.
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version) VALUES (0)")
        logger.info("Migration v5→v6 complete.")
        import sys

        print(
            "\n⚠ Upgraded to schema v6 (full paths for nested mailboxes).\n"
            "  The index was cleared and the sync now running rebuilds it —\n"
            "  searches return partial results until it completes.\n",
            file=sys.stderr,
        )

    conn.execute("UPDATE schema_version SET version = ?", (to_version,))
    conn.commit()


def rebuild_fts_index(conn: sqlite3.Connection) -> None:
    """
    Rebuild the FTS index from the emails table.

    Use this after bulk inserts without triggers or to fix corruption.
    """
    conn.execute("INSERT INTO emails_fts(emails_fts) VALUES('rebuild')")
    conn.commit()


def repair_fts_index(conn: sqlite3.Connection) -> bool:
    """
    Rebuild the FTS index if its document count differs from ``emails``.

    Indexes written before ``recursive_triggers`` was enabled keep the
    tokens of every row that INSERT OR REPLACE overwrote. Those entries
    never surface (the join to ``emails`` drops them) but they inflate
    the index, skew BM25 statistics, and fail FTS5's content check.
    FTS5 keeps one document-size row per indexed document, so comparing
    that count with ``emails`` detects the drift in one cheap query; the
    rebuild then runs once and the counts stay equal.

    Returns:
        True if the index was rebuilt, False if it was already in step.
    """
    fts_docs, emails = conn.execute(
        "SELECT (SELECT COUNT(*) FROM emails_fts_docsize), "
        "(SELECT COUNT(*) FROM emails)"
    ).fetchone()
    if fts_docs == emails:
        return False

    logger.warning(
        "Search index out of step with emails (%d entries for %d rows); "
        "rebuilding it once",
        fts_docs,
        emails,
    )
    rebuild_fts_index(conn)
    return True


def optimize_fts_index(conn: sqlite3.Connection) -> None:
    """
    Optimize the FTS index for better query performance.

    Call periodically after many insertions.
    """
    conn.execute("INSERT INTO emails_fts(emails_fts) VALUES('optimize')")
    conn.commit()
