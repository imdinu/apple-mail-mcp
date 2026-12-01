"""File watcher for real-time index updates.

Watches ~/Library/Mail/V10/ for .emlx file changes and updates the index.

Uses watchfiles (Rust-based, efficient) to monitor:
- New emails → parse and add to index
- Deleted emails → remove from index

The watcher runs in a background thread and batches updates to avoid
overwhelming the database with rapid changes.
"""

from __future__ import annotations

import contextlib
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .disk import (
    EmlxParseError,
    EmlxSkipped,
    _infer_account_mailbox,
    find_mail_directory,
    parse_emlx,
    skip_reason,
)
from .schema import (
    CLEAR_PARSE_FAILURE_SQL,
    INSERT_EMAIL_SQL,
    RECORD_PARSE_FAILURE_SQL,
    create_connection,
    email_to_row,
    insert_attachments,
    parse_failure_row,
)

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

# Regex that gates which paths the watcher handles and extracts the
# message ID. ~/Library/Mail/V10/[AccountUUID]/[Mailbox].mbox/.../*.emlx
# The (account, mailbox) pair comes from disk._infer_account_mailbox, so
# watcher and disk sync cannot disagree on a row key. The mailbox group
# is greedy so a nested mailbox (Ablage.mbox/Nebenkosten.mbox, one .mbox
# per level) matches up to its leaf; the optional segment before Data/
# admits the per-mailbox store UUID.
PATH_PATTERN = re.compile(
    r"/V\d+/([^/]+)/(.+)\.mbox/(?:[^/]+/)?Data/.*?/(\d+)(?:\.partial)?\.emlx$"
)

# Constants for safety limits
MAX_PENDING_CHANGES = 10000  # Prevent unbounded memory growth
DELETE_BATCH_SIZE = 500  # SQLite variable limit safety
FILE_RETRY_DELAY_MS = 200  # Wait for Mail.app to finish writing
MAX_FILE_RETRIES = 3


class IndexWatcher:
    """
    Watches Mail directory for changes and updates the index.

    Usage:
        watcher = IndexWatcher(db_path, on_update=callback)
        watcher.start()
        # ... later ...
        watcher.stop()
    """

    def __init__(
        self,
        db_path: Path,
        on_update: Callable[[int, int], None] | None = None,
        debounce_ms: int = 500,
        exclude_account_uuids: set[str] | None = None,
    ):
        """
        Initialize the watcher.

        Args:
            db_path: Path to the index database
            on_update: Optional callback(added, removed) after processing
            debounce_ms: Milliseconds to wait before processing changes
            exclude_account_uuids: Account UUIDs whose new files must
                not be indexed. Paths carry the account UUID directly
                (see `_parse_path`), so no JXA is needed in the watcher
                thread. None/empty = index everything.
        """
        self.db_path = db_path
        self.on_update = on_update
        self.debounce_ms = debounce_ms
        self._exclude_account_uuids = exclude_account_uuids or set()

        self._mail_dir: Path | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        # Pending changes (debounced)
        self._pending_adds: dict[
            tuple[str, str, int], Path
        ] = {}  # (acc, mb, id) -> path
        self._pending_deletes: dict[tuple[str, str, int], Path] = {}
        self._pending_lock = threading.Lock()

        # Persistent connection for the watcher thread
        self._conn: sqlite3.Connection | None = None

    def start(self) -> bool:
        """
        Start watching for changes.

        Returns:
            True if started successfully, False if mail dir not found
        """
        try:
            self._mail_dir = find_mail_directory()
        except FileNotFoundError:
            logger.warning("Mail directory not found, watcher not started")
            return False

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._watch_loop,
            name="IndexWatcher",
            daemon=True,
        )
        self._thread.start()
        logger.info("File watcher started for %s", self._mail_dir)
        return True

    def stop(self, timeout: float = 5.0) -> None:
        """Stop watching and wait for thread to finish."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

        # Close persistent connection
        if self._conn:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

        logger.info("File watcher stopped")

    @property
    def is_running(self) -> bool:
        """Check if watcher is running."""
        return self._thread is not None and self._thread.is_alive()

    def _get_conn(self) -> sqlite3.Connection:
        """Get or create a persistent connection for this thread."""
        if self._conn is None:
            self._conn = create_connection(self.db_path)
        return self._conn

    def _watch_loop(self) -> None:
        """Main watch loop (runs in background thread)."""
        try:
            from watchfiles import Change, watch
        except ImportError:
            logger.error("watchfiles not installed, file watcher unavailable")
            return

        if not self._mail_dir:
            return

        logger.debug("Starting watch loop on %s", self._mail_dir)

        for changes in watch(
            self._mail_dir,
            stop_event=self._stop_event,
            debounce=self.debounce_ms,
            recursive=True,
        ):
            if self._stop_event.is_set():
                break

            # Collect changes
            for change_type, path_str in changes:
                if not path_str.endswith(".emlx"):
                    continue

                # Security: Validate path is within mail directory
                try:
                    path = Path(path_str).resolve()
                    if not str(path).startswith(str(self._mail_dir.resolve())):
                        logger.warning(
                            "Ignoring path outside mail dir: %s", path
                        )
                        continue
                except (OSError, ValueError) as e:
                    logger.warning("Invalid path %s: %s", path_str, e)
                    continue

                parsed = self._parse_path(path)
                if not parsed:
                    continue

                account, mailbox, message_id = parsed
                key = (account, mailbox, message_id)

                with self._pending_lock:
                    # Prevent unbounded memory growth
                    total_pending = len(self._pending_adds) + len(
                        self._pending_deletes
                    )
                    if total_pending >= MAX_PENDING_CHANGES:
                        logger.warning(
                            "Pending limit (%d) reached, clearing",
                            MAX_PENDING_CHANGES,
                        )
                        # Clear half to make room
                        self._pending_adds.clear()

                    if change_type == Change.added:
                        self._pending_adds[key] = path
                        self._pending_deletes.pop(key, None)
                    elif change_type == Change.deleted:
                        # A rename (NNN.partial.emlx → NNN.emlx) is a
                        # delete and an add for the same key, in no
                        # guaranteed order. A delete of a different
                        # file must not cancel the add.
                        if self._pending_adds.get(key, path) == path:
                            self._pending_deletes[key] = path
                            self._pending_adds.pop(key, None)
                    elif change_type == Change.modified:
                        # Treat as add (re-index)
                        self._pending_adds[key] = path

            # Process after debounce period
            self._process_pending()

    def _parse_path(self, path: Path) -> tuple[str, str, int] | None:
        """
        Extract account, mailbox, and message ID from path.

        Returns:
            (account_name, mailbox_name, message_id) or None if invalid
        """
        match = PATH_PATTERN.search(str(path))
        if not match:
            return None

        try:
            message_id = int(match.group(3))
        except ValueError:
            return None

        # The (account, mailbox) pair is part of the row key, so derive
        # it with the disk sync's parser rather than a second one: two
        # parsers drifted apart before (#105). The regex only gates
        # which paths the watcher handles. Account is the UUID (more
        # reliable than trying to map names).
        mail_dir = Path(str(path)[: match.start(1) - 1])
        # The pattern takes the leftmost "/V<digits>/", which is a
        # parent directory when the store sits below one that looks
        # the same (/Volumes/V2/…/Mail/V10). The watched directory is
        # the store, whatever lies above it.
        if self._mail_dir is not None:
            for root in (self._mail_dir, self._mail_dir.resolve()):
                if path.is_relative_to(root):
                    mail_dir = root
                    break
        account_name, mailbox_name = _infer_account_mailbox(path, mail_dir)

        return account_name, mailbox_name, message_id

    def _process_pending(self) -> None:
        """Process pending adds and deletes."""
        with self._pending_lock:
            adds = dict(self._pending_adds)
            deletes = dict(self._pending_deletes)
            self._pending_adds.clear()
            self._pending_deletes.clear()

        # The other half of a rename can land in an earlier or later
        # batch. If the message still has a file under its other name,
        # it was renamed, not deleted: re-read it instead.
        for key, path in list(deletes.items()):
            sibling = _sibling_emlx(path)
            if sibling.is_file():
                del deletes[key]
                adds.setdefault(key, sibling)

        if not adds and not deletes:
            return

        added_count = 0
        deleted_count = 0

        try:
            conn = self._get_conn()
        except sqlite3.Error as e:
            logger.error("Database error in watcher: %s", e)
            return

        # Deletes and adds commit as separate transactions. sqlite3
        # opens an implicit transaction on the first DML and holds it
        # until commit/rollback — without the rollback below, a failed
        # batch would leave partial work in an open transaction that
        # the NEXT batch's commit would silently persist.
        if deletes:
            try:
                delete_list = list(deletes)
                for i in range(0, len(delete_list), DELETE_BATCH_SIZE):
                    batch = delete_list[i : i + DELETE_BATCH_SIZE]
                    # Use composite key for deletion
                    for account, mailbox, msg_id in batch:
                        sql = """DELETE FROM emails WHERE account = ?
                                 AND mailbox = ? AND message_id = ?"""
                        conn.execute(sql, (account, mailbox, msg_id))
                    deleted_count += len(batch)
                conn.commit()
            except sqlite3.Error as e:
                logger.error("Database error in watcher deletes: %s", e)
                deleted_count = 0
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()

        try:
            # Process adds with retry for files still being written
            for key, path in adds.items():
                account, mailbox, _ = key
                # account is the UUID directory (see _parse_path).
                # Excluded accounts must never enter the index, even
                # via the live watcher.
                if account in self._exclude_account_uuids:
                    continue
                email = None
                last_error: BaseException | None = None

                # Retry logic for race condition with Mail.app writing
                for attempt in range(MAX_FILE_RETRIES):
                    try:
                        email = parse_emlx(path)
                        if email:
                            break
                    except EmlxParseError as e:
                        # parse_emlx wraps the exceptions it does not
                        # handle itself (#125). A read error underneath
                        # may be Mail.app still writing the file — retry
                        # it like a bare OSError; any other cause is
                        # final and goes to the DLQ.
                        cause = e.cause
                        last_error = cause
                        if isinstance(cause, OSError):
                            if attempt < MAX_FILE_RETRIES - 1:
                                logger.debug(
                                    "Retry %d for %s: %s",
                                    attempt + 1,
                                    path,
                                    cause,
                                )
                                time.sleep(FILE_RETRY_DELAY_MS / 1000)
                                continue
                            logger.warning(
                                "Failed to parse %s after retries: %s",
                                path,
                                cause,
                            )
                            break
                        logger.warning("Error parsing %s: %s", path, cause)
                        break
                    except OSError as e:
                        last_error = e
                        if attempt < MAX_FILE_RETRIES - 1:
                            logger.debug(
                                "Retry %d for %s: %s", attempt + 1, path, e
                            )
                            time.sleep(FILE_RETRY_DELAY_MS / 1000)
                        else:
                            logger.warning(
                                "Failed to parse %s after retries: %s", path, e
                            )
                    except (ValueError, UnicodeDecodeError) as e:
                        last_error = e
                        logger.warning("Error parsing %s: %s", path, e)
                        break
                    except Exception as e:
                        last_error = e
                        logger.warning(
                            "Unexpected error parsing %s: %s", path, e
                        )
                        break

                # Record (or clear) the DLQ entry for this path. Doing this
                # inside the loop iteration keeps the same conn / batch as
                # the email insert below.
                if email is None and last_error is None:
                    # Passed over without an error: too large, or not
                    # a message file. Recorded with its reason.
                    reason = skip_reason(path)
                    if reason is not None:
                        last_error = EmlxSkipped(reason)
                if email is None and last_error is not None:
                    try:
                        conn.execute(
                            RECORD_PARSE_FAILURE_SQL,
                            parse_failure_row(
                                str(path), account, mailbox, last_error
                            ),
                        )
                    except sqlite3.Error as e:
                        # The DLQ insert itself failed — the failure
                        # signal is now lost. Likely indicates a deeper
                        # problem (disk full, DB corruption,
                        # schema-version mismatch). Log at ERROR so it
                        # surfaces in default-config logging instead of
                        # being swallowed at WARNING level. (#77)
                        logger.error(
                            "DLQ write failed for %s — parse failure "
                            "signal lost (cause: %s). Check disk "
                            "space and DB integrity.",
                            path,
                            e,
                        )
                elif email is not None:
                    # Successful parse — clear any prior DLQ entry. Cheap
                    # no-op DELETE when the path was never in the DLQ.
                    try:
                        conn.execute(CLEAR_PARSE_FAILURE_SQL, (str(path),))
                    except sqlite3.Error:
                        pass

                if email:
                    try:
                        attachments = email.attachments or []
                        row = email_to_row(
                            {
                                "id": email.id,
                                "subject": email.subject,
                                "sender": email.sender,
                                "content": email.content,
                                "date_received": email.date_received,
                            },
                            account,
                            mailbox,
                            str(path),
                            attachment_count=len(attachments),
                        )
                        cursor = conn.execute(INSERT_EMAIL_SQL, row)

                        if attachments and cursor.lastrowid is not None:
                            insert_attachments(
                                conn, cursor.lastrowid, attachments
                            )

                        added_count += 1
                    except sqlite3.IntegrityError as e:
                        logger.debug("Duplicate email %s: %s", key, e)
                    except sqlite3.Error as e:
                        logger.error("Database error for %s: %s", key, e)

            conn.commit()

        except sqlite3.Error as e:
            logger.error("Database error in watcher adds: %s", e)
            added_count = 0
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()

        # The watcher is the sync for as long as it runs: record when
        # it last applied a change, so `status` and search can tell a
        # live index from one nobody is updating.
        if added_count or deleted_count:
            try:
                conn.execute(
                    """INSERT OR REPLACE INTO sync_state
                       (account, mailbox, last_sync, message_count)
                       VALUES ('_global', '_sync', ?, 0)""",
                    (datetime.now().isoformat(),),
                )
                conn.commit()
            except sqlite3.Error as e:
                logger.warning("Could not record watcher sync time: %s", e)
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()

        # Notify callback
        if self.on_update and (added_count or deleted_count):
            try:
                self.on_update(added_count, deleted_count)
            except Exception as e:  # Broad: user callback
                logger.warning("Error in on_update callback: %s", e)

        if added_count or deleted_count:
            logger.debug(
                "Processed: +%d -%d emails", added_count, deleted_count
            )


def _sibling_emlx(path: Path) -> Path:
    """The same message's file under its other name.

    Mail keeps a partially downloaded message as ``NNN.partial.emlx``
    and renames it to ``NNN.emlx`` once the rest arrives.
    """
    name = path.name
    if name.endswith(".partial.emlx"):
        return path.with_name(name[: -len(".partial.emlx")] + ".emlx")
    return path.with_name(name[: -len(".emlx")] + ".partial.emlx")


def create_watcher(
    db_path: Path,
    on_update: Callable[[int, int], None] | None = None,
) -> IndexWatcher:
    """
    Create and return a new IndexWatcher.

    Args:
        db_path: Path to the index database
        on_update: Optional callback(added, removed) after changes

    Returns:
        Configured IndexWatcher (call .start() to begin watching)
    """
    return IndexWatcher(db_path, on_update=on_update)
