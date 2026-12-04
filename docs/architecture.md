# Architecture

Apple Mail MCP uses a **4-layer hybrid access pattern** — disk-first reads for single emails (~1-5ms), direct Envelope Index SQLite reads for listings, FTS5 for search, and JXA as a fallback for real-time operations.

## Project Structure

```
src/apple_mail_mcp/
├── __init__.py         # CLI entry point, exports main()
├── cli.py              # CLI commands (index, status, rebuild, serve)
├── server.py           # FastMCP server with 11 MCP tools + 1 resource
├── config.py           # Layered config: CLI > env > config.toml > defaults
├── builders.py         # QueryBuilder, AccountsQueryBuilder
├── executor.py         # run_jxa(), execute_with_core(), execute_query()
├── index/              # FTS5 search index module
│   ├── __init__.py     # Exports IndexManager
│   ├── schema.py       # SQLite schema v6 (full mailbox paths, DLQ + attachments)
│   ├── lock.py         # IndexLock — cross-process single-writer flock
│   ├── accounts.py     # AccountMap — account name↔UUID cache
│   ├── envelope_direct.py  # Direct Envelope Index SQLite reads
│   ├── manager.py      # IndexManager class (singleton)
│   ├── disk.py         # .emlx reading + get_disk_inventory()
│   ├── sync.py         # Disk-based state reconciliation
│   ├── search.py       # FTS5 search functions
│   ├── mailbox_resolver.py  # Mailbox name → stored full path(s) (#107)
│   └── watcher.py      # Real-time file watcher
└── jxa/
    ├── __init__.py     # Exports MAIL_CORE_JS
    └── mail_core.js    # Shared JXA utilities (MailCore object)
```

## Hybrid Access Pattern

| Access Method | Use Case | Latency | When Used |
|---------------|----------|---------|-----------|
| **Disk (Single)** | Read single email by ID | ~1–5ms | `get_email()` Strategy 0 |
| **Envelope Index SQL** | List accounts, list emails by metadata | ~1–5ms | `list_accounts()` (warm cache), `get_emails()` Strategy 0 |
| **JXA (Live)** | Real-time ops, fallback path | ~100–300ms | `get_email()` Strategies 1-3, `list_mailboxes()`, fallback for `get_emails()` and no-index `search()` |
| **FTS5 (Cached)** | Body search, complex filtering | ~2–10ms | `search()` |
| **Disk (Batch)** | Initial indexing, sync | ~15ms/100 emails | `index` command, startup |

## Layer Separation

### 1. MCP Tools (`server.py`)

The 11 MCP tools are the public API. Each tool resolves defaults, picks the right access method, and returns typed results.

### 2. MCP Resources (`server.py`)

`index://status` is the only resource — a read-only JSON snapshot of FTS5 index health (counts, size, last sync, staleness, DLQ failure count). Lets MCP clients assess index state without invoking a tool. Wraps `IndexManager.get_stats()`; the disk-walk for `disk_email_count` runs via `asyncio.to_thread` so it doesn't block the event loop.

### 3. Query Builder (`builders.py`)

Constructs JXA scripts from Python using a builder pattern. Prevents JXA injection by design — all user input is serialized via `json.dumps()`.

```python
query = (
    QueryBuilder()
    .from_mailbox("Work", "INBOX")
    .select("standard")
    .where("data.readStatus[i] === false")
    .order_by("date_received", descending=True)
    .limit(10)
)
```

### 4. JXA Executor (`executor.py`)

Runs JXA scripts via `osascript -l JavaScript` as async subprocesses. Every script gets `MAIL_CORE_JS` prepended — a shared library that provides batch property fetching and date helpers.

### 5. Index Module (`index/`)

Self-contained SQLite + FTS5 search system:

- **`manager.py`** — `IndexManager` singleton, orchestrates build/sync/search
- **`disk.py`** — reads `.emlx` files directly (30x faster than JXA)
- **`sync.py`** — state reconciliation between DB and filesystem
- **`search.py`** — FTS5 queries with BM25 ranking and special character escaping
- **`mailbox_resolver.py`** — Maps a caller's mailbox value to the full paths stored in the index (`resolve_for_search`: exact → subtree → unambiguous leaf; `resolve_for_identity`: exact → unambiguous leaf). Case-insensitive and NFC/NFD-normalized; ambiguous leaves raise with copyable candidates
- **`schema.py`** — DDL with migrations, creates DB with `0600` permissions
- **`watcher.py`** — `watchfiles`-based real-time monitor

## Data Flow

### JXA Path (Real-Time Operations)

```
MCP Tool
  → QueryBuilder.build()
    → executor.execute_query()
      → MAIL_CORE_JS + script body
        → osascript -l JavaScript
          → JSON.parse(stdout)
```

### Disk Sync Path (Startup)

```
Server startup
  → IndexManager.sync_updates()
    → sync.sync_from_disk(conn, mail_dir)
      → disk.walk_message_dirs()      # list the message folders whose
                                      # modification time moved
        → Compare the listed files with the index: NEW, DELETED, MOVED
          → NEW: parse_emlx() → INSERT
          → DELETED: DELETE from DB
          → MOVED: parse_emlx() → REPLACE
```

### FTS5 Search Path

```
search(query, scope="all")
  → IndexManager.search()
    → search.fts5_search(conn, query, limit)
      → FTS5 MATCH with BM25 ranking
        → Return results with content snippets
```

### Disk Read Path

```
get_email(message_id)
  → IndexManager.find_email_path(id)
    → SQLite lookup → emlx_path
      → parse_emlx(path)
        → MIME headers + plist footer
          → Return email dict (no JXA needed)
```

### Strategy Cascade (`get_email`)

```
Strategy 0: Disk read (.emlx)     ← fastest (~1-5ms), requires index
    ↓ fail
Strategy 1: JXA specified mailbox ← uses account + mailbox params
    ↓ fail
Strategy 2: Index lookup + JXA   ← finds mailbox via SQLite, then JXA
    ↓ fail
Strategy 3: Iterate all mailboxes ← slowest, always works (with timeout)
```

All strategies return an identical response schema. Strategy 0 extracts read/flagged status from the plist footer flags bitmask (bit 0 = read, bit 4 = flagged) and `date_sent`, `reply_to`, `message_id`, and `to`/`cc` recipients from MIME headers. The JXA strategies read recipients via `MailCore.getRecipients()`.

---

For a deeper exploration of the `.emlx` file format, JXA IPC tradeoffs, and SQLite index design, see the **[Architecture Deep Dive](architecture-deep-dive.md)**.

---

## Design Patterns

| Pattern | Location | Purpose |
|---------|----------|---------|
| **Builder** | `QueryBuilder` | Safe JXA script construction |
| **Singleton** | `IndexManager` | Single SQLite writer, one file watcher |
| **Facade** | `MailCore` (JS) | Clean API over verbose Apple Events |
| **Factory** | `create_connection()` | Consistent DB configuration |
| **State Reconciliation** | `sync_from_disk()` | Fast diff-based sync |

## Batch Property Fetching

The key performance optimization. Naive JXA iteration triggers a separate Apple Event IPC round-trip for **each property of each message**. Batch fetching gets all values in a single call:

```javascript
// SLOW: 54s for 50 emails (1 IPC per property per message)
for (let msg of inbox.messages()) {
    results.push({ from: msg.sender() });
}

// FAST: 0.6s for 50 emails (1 IPC per property for ALL messages)
const data = MailCore.batchFetch(msgs, ["sender", "subject"]);
for (let i = 0; i < data.sender.length; i++) {
    results.push({ from: data.sender[i] });
}
```

This is **87x faster** because Apple Events uses a single array-return call instead of N individual round-trips.

## Security

| Threat | Mitigation | Location |
|--------|------------|----------|
| SQL Injection | Parameterized queries (`?` placeholders) | `search.py`, `sync.py` |
| JXA Injection | `json.dumps()` serialization | `executor.py`, `builders.py` |
| FTS5 Query Injection | Special character escaping | `search.py` |
| XSS via HTML Emails | BeautifulSoup HTML→text parsing | `disk.py` |
| DoS via Large Files | 25 MB file size limit | `disk.py` |
| Path Traversal | Path validation in watcher | `watcher.py` |
| Data Exposure | DB created with `0600` permissions | `schema.py` |
