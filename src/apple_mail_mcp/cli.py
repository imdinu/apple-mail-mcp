"""Command-line interface for apple-mail-mcp.

Provides commands for:
- serve:   Run the MCP server (default)
- init:    Write a commented config.toml template
- index:   Build search index from disk (requires Full Disk Access)
- status:  Show index statistics
- rebuild: Force rebuild the index

Usage:
    apple-mail-mcp            # Run MCP server (default)
    apple-mail-mcp serve      # Run MCP server explicitly
    apple-mail-mcp --watch    # Run with real-time index updates
    apple-mail-mcp init       # Write config.toml template
    apple-mail-mcp index      # Build index from disk
    apple-mail-mcp status     # Show index status
    apple-mail-mcp rebuild    # Force rebuild index
"""

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, TypeVar

import cyclopts

from .choices import EmailFilter, SearchScope
from .config import get_index_path

if TYPE_CHECKING:
    from .index import IndexLock, IndexManager

T = TypeVar("T")


def _run_optionally_profiled(
    op: Callable[[], T], profile_path: Path | None
) -> T:
    """Run `op()` directly, or wrap it in cProfile if a path is given.

    cProfile is stdlib — no extra dependencies. Profile the whole
    callable so the dump captures end-to-end cost (walk, parse,
    SQL inserts, FTS rebuild). Documented in docs/profiling.md.
    """
    if profile_path is None:
        return op()
    import cProfile

    result_holder: list[T] = []

    def runner() -> None:
        result_holder.append(op())

    cProfile.runctx("runner()", globals(), locals(), str(profile_path))
    return result_holder[0]


app = cyclopts.App(
    name="apple-mail-mcp",
    help="Fast MCP server for Apple Mail with FTS5 search index.",
)


def _format_size(size_mb: float) -> str:
    """Format file size for display."""
    if size_mb < 1:
        return f"{size_mb * 1024:.1f} KB"
    return f"{size_mb:.1f} MB"


def _format_time(seconds: float) -> str:
    """Format duration for display."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    secs = seconds % 60
    return f"{minutes}m {secs:.1f}s"


def _progress_bar(current: int, total: int | None, width: int = 40) -> str:
    """Create a progress bar string."""
    if total is None or total == 0:
        # Indeterminate progress
        return f"[{'=' * (current % width)}>]"

    pct = min(current / total, 1.0)
    filled = int(width * pct)
    bar = "=" * filled + "-" * (width - filled)
    return f"[{bar}] {pct * 100:.0f}%"


def _index_writer_retry_loop(
    lock: "IndexLock",
    manager: "IndexManager",
    on_promote: Callable[[], None],
    interval: float,
    ready: Callable[[], bool] = lambda: True,
) -> None:
    """Retry the index writer lock until this instance wins it (#106).

    Runs in a daemon thread on index-passive server instances. The
    lock frees when the writer exits or stands down, so a survivor
    promotes within one interval: it flips ``index_writer`` and runs
    the same sync-then-watch path a winning startup would have.
    ``ready`` gates the attempt — an instance with no index to write
    leaves the lock alone until one exists.
    """
    while True:
        time.sleep(interval)
        if not ready():
            continue
        if lock.try_acquire():
            manager.index_writer = True
            print(
                "Index writer lock acquired — promoting to writer",
                file=sys.stderr,
                flush=True,
            )
            on_promote()
            return


def _stand_down(lock: "IndexLock", manager: "IndexManager") -> None:
    """Give up the index writer role (#130, #122).

    The lock is held only while this process is the one writing. Going
    index-passive first turns the opportunistic write paths into no-ops
    before another process can take the lock.
    """
    manager.index_writer = False
    lock.release()


# How long CLI write commands (index/rebuild) wait for the index
# writer lock before giving up with instructions.
_CLI_LOCK_TIMEOUT_SEC = 30.0

# One warning per process for a sync that cannot read the Mail store
# (#110) — a promoted writer retries the same sync, and repeating the
# notice every cycle would train the reader to ignore it.
_sync_blocked_warned = False


def _warn_sync_blocked(reason: str) -> None:
    """Report a sync that could not read the Mail store.

    Without this the sync returns 0 changes and the server reports
    "Index up to date", so an index that stopped updating months ago
    looks healthy while search silently decays.
    """
    global _sync_blocked_warned
    if _sync_blocked_warned:
        return
    _sync_blocked_warned = True

    if reason == "permission":
        detail = (
            "Full Disk Access is not granted to the process running "
            "the server, so ~/Library/Mail could not be read.\n"
            "  Grant it in System Settings → Privacy & Security → "
            "Full Disk Access, then restart the server."
        )
    else:
        detail = (
            "The Apple Mail data directory was not found. Ensure Mail "
            "has been set up and used on this Mac."
        )

    print(
        f"Warning: index sync could not read your mail — the index is "
        f"NOT up to date and search results will be stale.\n  {detail}",
        file=sys.stderr,
        flush=True,
    )


def _acquire_cli_index_lock(manager: "IndexManager") -> "IndexLock":
    """Acquire the index writer lock for a CLI write command (#106).

    A server running a file watcher holds the lock for its lifetime,
    so after a short wait this exits with status 1 and names the
    holder rather than racing the watcher (that race is documented as
    unsafe in ``IndexManager.build_from_disk``). A waiting server
    acquires the lock within its retry interval once the CLI command
    finishes.
    """
    from .index import IndexLock

    lock = IndexLock(manager.db_path)
    if lock.try_acquire():
        return lock
    print(
        "Index locked by another process (a running server?) — "
        f"waiting up to {_CLI_LOCK_TIMEOUT_SEC:.0f}s...",
        file=sys.stderr,
    )
    if lock.acquire(timeout=_CLI_LOCK_TIMEOUT_SEC):
        return lock
    holder = lock.holder()
    who = holder.describe() if holder else "another process"
    print(
        f"✗ The index writer lock is held by {who} — a running "
        "apple-mail-mcp server with --watch, or another index command. "
        "Stop it and retry.",
        file=sys.stderr,
    )
    sys.exit(1)


def _run_serve(watch: bool = False, read_only: bool = False) -> None:
    """Internal function to run the MCP server."""
    import threading

    from .config import set_read_only_mode
    from .index import IndexManager
    from .server import FastMCPUnavailableError, mcp

    # Build the server before taking the index lock or starting a sync:
    # an environment that cannot import fastmcp exits here with the
    # repair instruction and leaves the index to other instances.
    try:
        mcp.server  # noqa: B018
    except FastMCPUnavailableError as e:
        print(e, file=sys.stderr)
        sys.exit(1)

    if read_only:
        set_read_only_mode(True)
        print("Read-only mode enabled", file=sys.stderr)

    manager = IndexManager.get_instance()

    # Clean up old attachment files
    try:
        from .server import _cleanup_old_attachments

        _cleanup_old_attachments()
    except Exception:
        pass

    from .config import get_lock_retry_seconds
    from .index import IndexLock

    # Single-writer coordination (#106): only one process may write
    # the index, and it holds the lock only while it is writing
    # (#130, #122). The lock object must outlive this function's sync
    # block — the frame stays alive while mcp.run() blocks below.
    index_lock = IndexLock(manager.db_path)
    interval = get_lock_retry_seconds()

    def _writer_duties() -> None:
        """Sync, then watch. Runs with the writer lock held and gives
        it up whenever this process will not write again."""
        blocked = False
        try:
            start = time.time()
            count = manager.sync_updates()
            elapsed = time.time() - start
            if manager.last_sync_blocked:
                # A blocked sync also returns 0 changes. Reporting
                # "up to date" here is how a once-good index goes
                # quietly stale for months (#110).
                blocked = True
                _warn_sync_blocked(manager.last_sync_blocked)
            elif count > 0:
                print(
                    f"Background sync: {count} changes "
                    f"({_format_time(elapsed)})",
                    file=sys.stderr,
                )
            else:
                print(
                    f"Index up to date ({_format_time(elapsed)})",
                    file=sys.stderr,
                )
        except Exception as e:
            print(
                f"Warning: Background sync failed: {e}",
                file=sys.stderr,
            )

        if blocked:
            # This process cannot read the Mail store, and a Full Disk
            # Access grant only reaches a restarted process — so it
            # stops contending and leaves the lock to an instance
            # that can sync.
            _stand_down(index_lock, manager)
            print(
                "Released the index writer lock so another instance "
                "can keep the index up to date.",
                file=sys.stderr,
                flush=True,
            )
            return

        # Start watcher only after sync completes
        if watch:
            try:

                def on_update(added: int, removed: int) -> None:
                    if added or removed:
                        print(
                            f"Index updated: +{added} -{removed}",
                            file=sys.stderr,
                        )

                if manager.start_watcher(on_update=on_update):
                    print("File watcher started", file=sys.stderr)
                    return
            except Exception as e:
                print(
                    f"Warning: File watcher failed: {e}",
                    file=sys.stderr,
                )

        # No watcher is running, so nothing in this process writes the
        # index again. Releasing lets `apple-mail-mcp sync`, `index`
        # and other instances write while this server keeps serving.
        _stand_down(index_lock, manager)

    def _wait_for_writer_role() -> None:
        retry_thread = threading.Thread(
            target=_index_writer_retry_loop,
            args=(
                index_lock,
                manager,
                _writer_duties,
                interval,
                manager.has_index,
            ),
            daemon=True,
        )
        retry_thread.start()

    if manager.has_index():
        if index_lock.try_acquire():
            sync_thread = threading.Thread(target=_writer_duties, daemon=True)
            sync_thread.start()
            print(
                "Syncing index in background...",
                file=sys.stderr,
                flush=True,
            )
        else:
            manager.index_writer = False
            print(
                "Another instance is syncing the index — running "
                f"index-passive (retrying every {interval:.0f}s)",
                file=sys.stderr,
                flush=True,
            )
            _wait_for_writer_role()
    else:
        # Serving with no index at all is legal — subject and sender
        # searches fall back to live Mail queries — but body search
        # is unavailable, and nothing else says so (#110).
        print(
            f"No search index found at {manager.db_path} — body search "
            "is unavailable and subject/sender searches fall back to "
            "slower live queries.\n  Run 'apple-mail-mcp index' to "
            "build it (needs Full Disk Access for your terminal).",
            file=sys.stderr,
            flush=True,
        )
        # Nothing to write yet: stay index-passive without the lock,
        # so `apple-mail-mcp index` can build straight away and this
        # instance cannot create a competing database file. It picks
        # the index up within one retry interval of it appearing.
        manager.index_writer = False
        _wait_for_writer_role()

    mcp.run()


@app.command
def serve(
    watch: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--watch", "-w"],
            help="Watch for new emails and update index in real-time",
        ),
    ] = False,
    verbose: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--verbose", "-v"],
            help="Enable verbose output",
        ),
    ] = False,
    read_only: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--read-only", "-r"],
            help="Disable write operations (v0.3.0+)",
        ),
    ] = False,
) -> None:
    """
    Run the MCP server.

    This is the default command when no subcommand is specified.
    The server provides email search and access tools to MCP clients.

    At startup, the index is automatically synced with disk (fast, <5s).
    Use --watch to enable real-time index updates when emails arrive.

    Serving an existing index needs no Full Disk Access. Keeping it
    fresh does: grant FDA to the app that launches this server (your
    MCP client), otherwise the startup sync reads nothing and a
    warning is printed.
    """
    _run_serve(watch=watch, read_only=read_only)


@app.command
def index(
    verbose: Annotated[
        bool,
        cyclopts.Parameter(name=["--verbose", "-v"], help="Show progress"),
    ] = False,
    profile: Annotated[
        Path | None,
        cyclopts.Parameter(
            name=["--profile"],
            help="Write a cProfile dump to this path for performance analysis",
        ),
    ] = None,
) -> None:
    """
    Build the search index from disk.

    Reads .emlx files directly from ~/Library/Mail/V10/ for fast indexing.
    This is much faster than fetching via JXA (~30x faster).

    IMPORTANT: Requires Full Disk Access for the terminal app you run it in.
    Grant access in System Settings → Privacy & Security → Full Disk Access.
    """
    from .index import IndexManager

    manager = IndexManager()
    with _acquire_cli_index_lock(manager):
        # Announce only once the lock is won — otherwise a contended
        # run interleaves "Building..." with the waiting/error output.
        print("Building search index from disk...")
        print(f"Index location: {get_index_path()}")
        if profile:
            print(f"Profiling: writing cProfile dump to {profile}")
        print()

        start = time.time()
        last_report = start

        def progress(current: int, total: int | None, message: str) -> None:
            nonlocal last_report
            now = time.time()

            # Throttle updates to avoid spam
            if now - last_report < 0.5 and total is None:
                return
            last_report = now

            if verbose:
                if total:
                    bar = _progress_bar(current, total)
                    print(f"\r{bar} {message}", end="", flush=True)
                else:
                    print(f"\r{message}", end="", flush=True)

        try:
            callback = progress if verbose else None
            count = _run_optionally_profiled(
                lambda: manager.build_from_disk(progress_callback=callback),
                profile_path=profile,
            )
            elapsed = time.time() - start

            if verbose:
                print()  # Newline after progress

            print()
            print(f"✓ Indexed {count:,} emails in {_format_time(elapsed)}")

            stats = manager.get_stats()
            print(f"  Mailboxes: {stats.mailbox_count}")
            print(f"  Database size: {_format_size(stats.db_size_mb)}")

        except PermissionError as e:
            print(f"\n✗ Permission denied: {e}", file=sys.stderr)
            print("\nTo fix this:", file=sys.stderr)
            print("  1. Open System Settings", file=sys.stderr)
            print(
                "  2. Privacy & Security → Full Disk Access",
                file=sys.stderr,
            )
            print(
                "  3. Add and enable the terminal app you are using "
                "(Terminal, iTerm, …)",
                file=sys.stderr,
            )
            print("  4. Restart it and try again", file=sys.stderr)
            sys.exit(1)

        except FileNotFoundError as e:
            print(f"\n✗ Not found: {e}", file=sys.stderr)
            sys.exit(1)

        except Exception as e:
            print(f"\n✗ Error: {e}", file=sys.stderr)
            sys.exit(1)


@app.command(name="sync")
def cli_sync(
    verbose: Annotated[
        bool,
        cyclopts.Parameter(name=["--verbose", "-v"], help="Show progress"),
    ] = False,
    full: Annotated[
        bool,
        cyclopts.Parameter(
            name="--full",
            help="List every message folder, not only the changed ones",
        ),
    ] = False,
) -> None:
    """
    Bring the search index up to date with the mail on disk.

    Applies what changed since the last sync — new, deleted and moved
    messages — which takes seconds where `index` re-reads every message.
    It lists only the message folders whose modification time has moved
    since the last sync. `--full` lists all of them, which also retries
    files that could not be indexed before.

    IMPORTANT: Requires Full Disk Access for the terminal app you run it in.
    Grant access in System Settings → Privacy & Security → Full Disk Access.
    """
    from .index import IndexManager

    manager = IndexManager()

    if not manager.has_index():
        print(
            f"✗ No index found at {get_index_path()}.\n"
            "  Run 'apple-mail-mcp index' to build it.",
            file=sys.stderr,
        )
        sys.exit(1)

    with _acquire_cli_index_lock(manager):
        start = time.time()

        def progress(current: int, total: int | None, message: str) -> None:
            if total:
                bar = _progress_bar(current, total)
                print(f"\r{bar} {message}", end="", flush=True)
            else:
                print(f"\r{message}", end="", flush=True)

        try:
            changes = manager.sync_updates(
                progress_callback=progress if verbose else None,
                full=full,
            )
        except Exception as e:
            print(f"\n✗ Error: {e}", file=sys.stderr)
            sys.exit(1)

        if verbose:
            print()

        if manager.last_sync_blocked == "permission":
            print(
                "✗ Could not read ~/Library/Mail — Full Disk Access is "
                "not granted to this terminal.\n"
                "  Grant it in System Settings → Privacy & Security → "
                "Full Disk Access, then restart the terminal.",
                file=sys.stderr,
            )
            sys.exit(1)
        if manager.last_sync_blocked:
            print(
                "✗ The Apple Mail data directory was not found. Ensure "
                "Mail has been set up and used on this Mac.",
                file=sys.stderr,
            )
            sys.exit(1)

        elapsed = _format_time(time.time() - start)
        result = manager.last_sync_result
        if changes == 0 or result is None:
            print(f"✓ Index already up to date ({elapsed})")
        else:
            print(
                f"✓ Synced in {elapsed}: {result.added:,} added, "
                f"{result.deleted:,} deleted, {result.moved:,} moved"
            )
        if result is not None and result.skipped:
            print(
                f"  {result.skipped:,} file(s) skipped (over 25 MB, or "
                "not a message file) — see 'Skipped' in "
                "'apple-mail-mcp status'"
            )
        if result is not None and result.errors:
            print(
                f"  {result.errors:,} file(s) could not be parsed — "
                "see 'Failed parse' in 'apple-mail-mcp status'"
            )


@app.command
def status(
    verbose: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--verbose", "-v"],
            help="Enable verbose output",
        ),
    ] = False,
) -> None:
    """
    Show index statistics.

    Displays:
    - Email count and mailbox count
    - Last sync time and staleness
    - Database file size
    - The process holding the index writer lock, if any
    """
    from .index import IndexManager

    manager = IndexManager()

    if not manager.has_index():
        print("No index found.")
        print(f"Expected location: {get_index_path()}")
        print()
        print("Run 'apple-mail-mcp index' to build the index.")
        sys.exit(1)

    stats = manager.get_stats()

    print("Apple Mail MCP Index Status")
    print("=" * 40)
    print(f"Location:     {get_index_path()}")
    print(f"Emails:       {stats.email_count:,}")
    if stats.disk_email_count is not None:
        coverage = (
            stats.email_count / stats.disk_email_count * 100
            if stats.disk_email_count > 0
            else 0
        )
        print(
            f"On disk:      {stats.disk_email_count:,}"
            f" ({coverage:.0f}% indexed)"
        )
    print(f"Attachments:  {stats.attachment_count:,}")
    print(f"Mailboxes:    {stats.mailbox_count}")
    print(f"Database:     {_format_size(stats.db_size_mb)}")
    if stats.failed_jobs_count > 0:
        print(f"Failed parse: {stats.failed_jobs_count:,} (.emlx files in DLQ)")
    if stats.skipped_files_count > 0:
        print(
            f"Skipped:      {stats.skipped_files_count:,} file(s) not "
            "indexed (over 25 MB, or not a message file)"
        )
    if stats.capped_mailboxes > 0:
        print(
            f"Capped:       {stats.capped_mailboxes} mailbox(es) at"
            " APPLE_MAIL_INDEX_MAX_EMAILS — raise or unset to index more"
        )
    if stats.excluded_accounts:
        excluded = ", ".join(stats.excluded_accounts)
        print(f"Excluded:     {excluded} (hidden from the whole server)")
    print()

    if stats.last_sync:
        print(f"Last sync:    {stats.last_sync.strftime('%Y-%m-%d %H:%M:%S')}")
        if stats.staleness_hours is not None:
            if stats.staleness_hours < 1:
                staleness = f"{stats.staleness_hours * 60:.0f} minutes ago"
            elif stats.staleness_hours < 24:
                staleness = f"{stats.staleness_hours:.1f} hours ago"
            else:
                staleness = f"{stats.staleness_hours / 24:.1f} days ago"
            print(f"Staleness:    {staleness}")

    else:
        print("Last sync:    Never")

    from .index import IndexLock
    from .index.disk import find_mail_directory

    holder = IndexLock(manager.db_path).holder()
    print(f"Writer:       {holder.describe() if holder else 'none'}")
    try:
        find_mail_directory()
    except PermissionError:
        print(
            "Mail store:   not readable from this terminal "
            "(Full Disk Access is not granted)"
        )
    except FileNotFoundError:
        print("Mail store:   not found")

    if not stats.last_sync:
        print()
        print("⚠ No sync recorded. Run 'apple-mail-mcp index' to build.")
    elif holder is None and manager.is_stale():
        print()
        print("⚠ Index is stale. Run 'apple-mail-mcp sync' to refresh.")


@app.command
def rebuild(
    account: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--account", "-a"],
            help="Rebuild only this account (all if not specified)",
        ),
    ] = None,
    mailbox: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--mailbox", "-m"],
            help="Rebuild only this mailbox (requires --account)",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        cyclopts.Parameter(name=["--verbose", "-v"], help="Show progress"),
    ] = False,
    profile: Annotated[
        Path | None,
        cyclopts.Parameter(
            name=["--profile"],
            help="Write a cProfile dump to this path for performance analysis",
        ),
    ] = None,
) -> None:
    """
    Force rebuild the search index.

    Clears existing data and rebuilds from disk.
    Optionally scope to a specific account or mailbox.
    """
    if mailbox and not account:
        print("Error: --mailbox requires --account", file=sys.stderr)
        sys.exit(1)

    from .index import IndexManager

    scope = "entire index"
    if account and mailbox:
        scope = f"{account}/{mailbox}"
    elif account:
        scope = f"account {account}"

    manager = IndexManager()
    with _acquire_cli_index_lock(manager):
        # Announce only once the lock is won — otherwise a contended
        # run interleaves "Rebuilding..." with the waiting/error output.
        print(f"Rebuilding {scope}...")
        if profile:
            print(f"Profiling: writing cProfile dump to {profile}")

        start = time.time()

        def progress(current: int, total: int | None, message: str) -> None:
            if verbose:
                print(f"\r{message}", end="", flush=True)

        try:
            count = _run_optionally_profiled(
                lambda: manager.rebuild(
                    account=account,
                    mailbox=mailbox,
                    progress_callback=progress if verbose else None,
                ),
                profile_path=profile,
            )
            elapsed = time.time() - start

            if verbose:
                print()

            print(f"✓ Rebuilt {count:,} emails in {_format_time(elapsed)}")

        except Exception as e:
            print(f"\n✗ Error: {e}", file=sys.stderr)
            sys.exit(1)


@app.default
def default_handler(
    watch: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--watch", "-w"],
            help="Watch for new emails and update index in real-time",
        ),
    ] = False,
    verbose: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--verbose", "-v"],
            help="Enable verbose output",
        ),
    ] = False,
    read_only: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--read-only", "-r"],
            help="Disable write operations (v0.3.0+)",
        ),
    ] = False,
) -> None:
    """Run the MCP server (default when no command specified)."""
    _run_serve(watch=watch, read_only=read_only)


@app.command(name="init")
def cli_init(
    force: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--force", "-f"],
            help="Overwrite an existing config.toml",
        ),
    ] = False,
) -> None:
    """
    Write a commented config.toml template to ~/.apple-mail-mcp/.

    The template documents every available key alongside its matching
    environment variable. Edit and uncomment to override defaults.
    Existing config files are not overwritten unless --force is given.
    """
    from .config import CONFIG_FILE_PATH, CONFIG_TEMPLATE

    path = CONFIG_FILE_PATH

    if path.exists() and not force:
        print(f"Config file already exists: {path}", file=sys.stderr)
        print("Use --force to overwrite.", file=sys.stderr)
        sys.exit(1)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CONFIG_TEMPLATE)
    path.chmod(0o600)

    print(f"✓ Wrote config template to {path}")
    print("Edit and uncomment keys to override defaults.")


# ========== Integration Generator ==========

integrate_app = cyclopts.App(
    name="integrate",
    help="Generate integration files for AI tools.",
)
app.command(integrate_app)


_CLAUDE_SKILL = """\
---
name: mail
description: Search and read Apple Mail emails via CLI
---

Use `apple-mail-mcp` CLI to access emails on this Mac.

## Search emails

```
!apple-mail-mcp search "keyword" --limit 20
```

Options:
- `--scope` / `-s`: all (default), subject, sender, body, attachments
- `--account` / `-a`: filter to a specific email account
- `--after`: only emails on/after this date (YYYY-MM-DD)
- `--before`: only emails before this date (YYYY-MM-DD)
- `--limit` / `-n`: max results (default: 20)
- `--no-highlight`: disable **term** markers in results

Examples:
```
!apple-mail-mcp search "quarterly report" --scope subject
!apple-mail-mcp search "invoice" --after 2026-01-01 --before 2026-04-01
!apple-mail-mcp search "Kim Foulds" --account Work
```

## Read full email

```
!apple-mail-mcp read <message_id>
```

Use the `id` from search results. Returns full content, attachments list, \
and metadata.

## List emails

```
!apple-mail-mcp emails --filter unread --limit 10
```

Filters: all, unread, flagged, today, last_7_days

## List accounts and mailboxes

```
!apple-mail-mcp accounts
!apple-mail-mcp mailboxes --account Work
```

## Extract attachment or links

```
!apple-mail-mcp extract <message_id> <filename>
!apple-mail-mcp extract <message_id>  # links mode
```

## Write operations (ask the user before each)

```
!apple-mail-mcp mark <message_id> --read     # --unread, --flag, --unflag
!apple-mail-mcp move <message_id> --to Trash # or Archive, Work/Projects
!apple-mail-mcp send --to a@b.com -s "Subj" -b "Body"   # saves a DRAFT
!apple-mail-mcp send ... --confirm           # sends — only on approval
```

Write commands fail with "read-only mode" if the server is configured
read-only; pass `-a <account>` / `-m <mailbox>` when the message is not
in the default account's INBOX.

## Output format

All commands return JSON. Use jq for filtering:
```
!apple-mail-mcp search "budget" | jq '.[].subject'
```
"""


@integrate_app.command
def claude() -> None:
    """Generate a Claude Code skill file.

    Outputs markdown to stdout. Pipe to a file:

        apple-mail-mcp integrate claude \\
            > ~/.claude/skills/apple-mail.md
    """
    print(_CLAUDE_SKILL)


# ========== CLI Wrappers for MCP Tools ==========


def _run_async(coro):
    """Run an async MCP tool function synchronously."""
    import asyncio

    return asyncio.run(coro)


def _print_json(data):
    """Print data as formatted JSON to stdout."""
    import json

    print(json.dumps(data, indent=2, ensure_ascii=False))


@app.command(name="search")
def cli_search(
    query: str,
    scope: Annotated[
        SearchScope,
        cyclopts.Parameter(
            name=["--scope", "-s"],
            help="Fields to match",
        ),
    ] = "all",
    account: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--account", "-a"],
            help="Filter to specific account",
        ),
    ] = None,
    mailbox: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--mailbox", "-m"],
            help="Filter to specific mailbox",
        ),
    ] = None,
    limit: Annotated[
        int,
        cyclopts.Parameter(name=["--limit", "-n"], help="Max results"),
    ] = 20,
    offset: Annotated[
        int,
        cyclopts.Parameter(name="--offset", help="Skip first N results"),
    ] = 0,
    before: Annotated[
        str | None,
        cyclopts.Parameter(help="Before date (YYYY-MM-DD)"),
    ] = None,
    after: Annotated[
        str | None,
        cyclopts.Parameter(help="After date (YYYY-MM-DD)"),
    ] = None,
    highlight: Annotated[
        bool,
        cyclopts.Parameter(help="Highlight matched terms"),
    ] = True,
) -> None:
    """Search emails using the FTS5 index."""
    from .server import search as _search

    try:
        result = _run_async(
            _search(
                query,
                account=account,
                mailbox=mailbox,
                scope=scope,
                limit=limit,
                offset=offset,
                before=before,
                after=after,
                highlight=highlight,
            )
        )
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


@app.command(name="read")
def cli_read(
    message_id: int,
    account: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--account", "-a"],
            help="Account name (speeds up lookup)",
        ),
    ] = None,
    mailbox: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--mailbox", "-m"],
            help="Mailbox name (speeds up lookup)",
        ),
    ] = None,
) -> None:
    """Read a single email with full content."""
    from .server import get_email

    try:
        result = _run_async(
            get_email(message_id, account=account, mailbox=mailbox)
        )
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


@app.command(name="emails")
def cli_emails(
    account: Annotated[
        str | None,
        cyclopts.Parameter(name=["--account", "-a"], help="Account name"),
    ] = None,
    mailbox: Annotated[
        str | None,
        cyclopts.Parameter(name=["--mailbox", "-m"], help="Mailbox name"),
    ] = None,
    filter: Annotated[
        EmailFilter,
        cyclopts.Parameter(
            name=["--filter", "-f"],
            help="Which emails to list",
        ),
    ] = "all",
    limit: Annotated[
        int,
        cyclopts.Parameter(name=["--limit", "-n"], help="Max results"),
    ] = 50,
) -> None:
    """List emails from a mailbox."""
    from .server import get_emails

    try:
        result = _run_async(
            get_emails(account, mailbox, filter=filter, limit=limit)
        )
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


@app.command(name="accounts")
def cli_accounts() -> None:
    """List all email accounts."""
    from .server import list_accounts

    try:
        result = _run_async(list_accounts())
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


@app.command(name="mailboxes")
def cli_mailboxes(
    account: Annotated[
        str | None,
        cyclopts.Parameter(name=["--account", "-a"], help="Account name"),
    ] = None,
) -> None:
    """List mailboxes for an account."""
    from .server import list_mailboxes

    try:
        result = _run_async(list_mailboxes(account))
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


# ---- write commands (mirror the write tools in server.py) ----------


@app.command(name="mark")
def cli_mark(
    message_ids: list[int],
    read: Annotated[
        bool | None,
        cyclopts.Parameter(
            name=["--read", "-r"],
            negative=["--unread", "-u"],
            help="--read marks read, --unread marks unread",
        ),
    ] = None,
    flagged: Annotated[
        bool | None,
        cyclopts.Parameter(
            name=["--flag", "-f"],
            negative=["--unflag", "-F"],
            help="--flag flags, --unflag unflags",
        ),
    ] = None,
    account: Annotated[
        str | None,
        cyclopts.Parameter(name=["--account", "-a"], help="Account name"),
    ] = None,
    mailbox: Annotated[
        str | None,
        cyclopts.Parameter(name=["--mailbox", "-m"], help="Mailbox name"),
    ] = None,
) -> None:
    """Mark messages read/unread and/or flagged/unflagged (JSON output)."""
    from .server import update_email_status

    try:
        result = _run_async(
            update_email_status(
                message_ids,
                read=read,
                flagged=flagged,
                account=account,
                mailbox=mailbox,
            )
        )
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


@app.command(name="move")
def cli_move(
    message_ids: list[int],
    target_mailbox: Annotated[
        str,
        cyclopts.Parameter(
            name=["--to", "-t"],
            help="Destination mailbox (e.g. Archive, Trash, Work/Projects)",
        ),
    ],
    account: Annotated[
        str | None,
        cyclopts.Parameter(name=["--account", "-a"], help="Account name"),
    ] = None,
    mailbox: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--mailbox", "-m"], help="Source mailbox name"
        ),
    ] = None,
) -> None:
    """Move messages to another mailbox (JSON output)."""
    from .server import move_email

    try:
        result = _run_async(
            move_email(
                message_ids,
                target_mailbox,
                account=account,
                mailbox=mailbox,
            )
        )
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


@app.command(name="send")
def cli_send(
    to: Annotated[
        list[str],
        cyclopts.Parameter(name=["--to"], help="Recipient (repeatable)"),
    ],
    subject: Annotated[
        str,
        cyclopts.Parameter(name=["--subject", "-s"], help="Subject line"),
    ],
    body: Annotated[
        str,
        cyclopts.Parameter(
            name=["--body", "-b"], help="Plain-text body ('-' reads stdin)"
        ),
    ],
    cc: Annotated[
        list[str] | None,
        cyclopts.Parameter(name=["--cc"], help="CC (repeatable)"),
    ] = None,
    bcc: Annotated[
        list[str] | None,
        cyclopts.Parameter(name=["--bcc"], help="BCC (repeatable)"),
    ] = None,
    account: Annotated[
        str | None,
        cyclopts.Parameter(
            name=["--account", "-a"], help="Account to send from"
        ),
    ] = None,
    confirm: Annotated[
        bool,
        cyclopts.Parameter(
            name=["--confirm"],
            help="Actually send. Without it a draft is saved.",
        ),
    ] = False,
) -> None:
    """Compose an email: draft by default, send with --confirm (JSON)."""
    from .server import send_email

    if body == "-":
        body = sys.stdin.read()

    try:
        result = _run_async(
            send_email(
                to,
                subject,
                body,
                cc=cc,
                bcc=bcc,
                account=account,
                confirm=confirm,
            )
        )
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


@app.command(name="extract")
def cli_extract(
    message_id: int,
    filename: Annotated[
        str | None,
        cyclopts.Parameter(
            help="Attachment filename (omit for links)",
        ),
    ] = None,
    account: Annotated[
        str | None,
        cyclopts.Parameter(name=["--account", "-a"], help="Account name"),
    ] = None,
    mailbox: Annotated[
        str | None,
        cyclopts.Parameter(name=["--mailbox", "-m"], help="Mailbox name"),
    ] = None,
) -> None:
    """Extract attachment or links from an email."""
    from .server import get_email_attachment, get_email_links

    try:
        if filename:
            result = _run_async(
                get_email_attachment(
                    message_id, filename, account=account, mailbox=mailbox
                )
            )
        else:
            result = _run_async(
                get_email_links(message_id, account=account, mailbox=mailbox)
            )
        _print_json(result)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    """Entry point for the CLI."""
    app()
