# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.3] - 2026-12-01

### Added

- **`apple-mail-mcp status` counts the files it did not index.** A message file over 25 MB, or a file ending in `.emlx` that is not a message, was passed over without a trace: absent from search and absent from every count. Each is now recorded with its reason, and `status` shows `Skipped: N file(s) not indexed`. `sync` reports how many it skipped, and the `index://status` resource has `skipped_files_count`. See [Troubleshooting](docs/troubleshooting.md#skipped-files-skipped-n-files-not-indexed).

### Fixed

- **Nested mailboxes are indexed under their full path.** Every level of a mailbox hierarchy is its own `.mbox` directory, and both path parsers stopped at the first one, so every child collapsed onto its outermost parent: `Ablage/Nebenkosten` was indexed as `Ablage`, and Gmail's `[Gmail]/All Mail`, `[Gmail]/Spam` and `[Gmail]/Trash` all became one mailbox `[Gmail]` — on one reported store 47% of the corpus. `search(mailbox="Nebenkosten")` returned nothing rather than an error. The index now stores full paths (`[Gmail]/Spam`), and the file watcher derives them with the same parser as the disk sync. (#105)
- **One mailbox resolver for every index lookup.** `search()` (all scopes, highlight, count, attachments) resolves its `mailbox` against the stored paths: exact full path, else the subtree below it (`mailbox="[Gmail]"` keeps working and covers its subfolders), else a bare folder name that only one mailbox has. A name that matches several mailboxes raises with copyable candidates — `Ambiguous mailbox "Ablage" — specify one of: mailbox="Ablage/Nebenkosten", mailbox="Archive/Ablage"` — instead of silently picking or merging. `exclude_mailboxes` never stops at the first rule that matches: it excludes the union of exact, subtree and folder-name matches (`"Drafts"` also drops `[Gmail]/Drafts`), resolved inside the query itself so mail arriving mid-search cannot slip past it. Lookups that pin down one message (`get_email`, `get_email_attachment`, stale-entry cleanup) never expand to a subtree, and compare case-insensitively now, as search already did. Folder names in that error never include excluded accounts. (#107)
- **A mailbox name resolves the same way while the index is filling.** A sync records every mailbox it found on disk before it stores the first message, so `mailbox="INBOX"` means `INBOX` even while its messages are still being indexed, and an empty mailbox is not mistaken for a nested one of the same name.
- **A message ID settles a folder name that several mailboxes share.** `get_email(42, mailbox="Archive")` finds the message when only one `Archive` holds it, and raises the ambiguity error, naming those mailboxes alone, when more than one does.
- **An index from before schema v2, or one without a version row, upgrades.** It failed on every start with `duplicate column name`.
- **The file watcher keys messages correctly when the Mail store sits below a directory named like `V2`.**
- **The permission error names the app that needs Full Disk Access.** It said "Grant Full Disk Access to Terminal" even when an MCP client had started the server; it now says to grant it to the app that runs the process. `index` and `sync` say "the terminal app you are using" where they said Terminal. (#124)
- **Non-ASCII mailbox names match as typed.** macOS stores mailbox names decomposed (NFD) while callers type them composed (NFC), so a byte-exact compare missed names like `Gelöschte Objekte` or `Çöp kutusu`. The resolver and the `get_emails()` fast path normalize both sides. (#120)
- **A subject or sender folded over several lines is stored as one line.** The line breaks of the fold used to stay in the indexed text.
- **Attachment names written as encoded words are decoded.** `filename="=?UTF-8?B?…?="` is listed, searched and retrieved by its readable name.

### Changed

- **New icon and header.** A letter with one highlighted line in an open envelope. It is the icon of the Claude Desktop bundle, the logo and favicon of the docs site, and the header of the README and of link previews.
- **A sync with nothing to do no longer lists every message file.** A sync records the modification time of each folder of message files and next time lists only the folders where it has moved, which is where a message was added, removed or renamed. On a store of 200,000 messages a no-change sync takes about 0.06 s; listing the files alone took about 5 s. `apple-mail-mcp sync --full` lists every folder, and also retries files that could not be indexed: such a file is otherwise looked at again when its folder next changes, not on every sync. The first sync after upgrading lists everything once. (#84)
- **Schema v6 re-indexes on upgrade.** Rows indexed before the fix hold collapsed mailbox names, which yields silently wrong search results. The first sync that can read `~/Library/Mail` clears the index and rebuilds it from disk, atomically and only once however many processes have the index open. A process that cannot sync, such as a server without Full Disk Access or a CLI `search`, leaves the index as it is. Searches are incomplete until that sync finishes. Restart every MCP client after upgrading: a 0.5.2 server left running does not know about full paths.
- **`exclude_mailboxes` leaves nested mailboxes out of the index too.** The default `["Drafts"]` now also skips `[Gmail]/Drafts` when indexing, by the same rule search uses to hide it, ignoring case. The index only skipped a top-level mailbox of exactly that name.
- **HTML mail is indexed the way it reads.** Each paragraph, list item, table cell and line break is a line of its own, and text inside inline formatting such as bold or a link stays on the line around it. A word split by formatting (`un<i>believ</i>able`) is indexed as one word, where it used to be three. Line breaks inside `<pre>` are kept; other runs of whitespace become one space.
- **A text file sent as an attachment is no longer part of the message body.** A `text/plain` or `text/html` part marked as an attachment is listed with the attachments only.

## [0.5.2] - 2026-11-30

### Added

- **`apple-mail-mcp sync`.** Applies what changed since the last sync — new, deleted and renamed messages — in seconds, where `index` re-reads every message. It reports the counts, and exits with status 1 if the terminal cannot read `~/Library/Mail` or no index exists yet. Use it to refresh the index from a terminal or a scheduled job when no running server can.
- **`apple-mail-mcp status` names the index writer.** A `Writer:` line shows the process holding the index writer lock (pid and start time) or `none`, and a `Mail store:` line appears when the terminal running `status` cannot read `~/Library/Mail`. Together with `Last sync` they show why an index has stopped updating without reaching for `lsof`.

- **`search()` says when the index is behind.** With the last sync more than an hour old and no running server holding the index writer lock, results come back as `{"result": [...], "note": "..."}`. The note gives the last sync time and points to `get_emails()` for recent mail and to `apple-mail-mcp sync`. An empty result for dates after the last sync returns that message as its hint, where it used to suggest trying other keywords.

### Changed

- **A server holds the index writer lock only while it is writing.** A server that takes the lock and then cannot sync, because the process that launched it lacks Full Disk Access, releases it at once and stops competing for it. A server without `--watch` releases it as soon as its startup sync finishes. A server started before any index exists leaves the lock alone and starts syncing within one retry interval of the index being built. Only a server with a running file watcher keeps the lock. Other instances take over within `lock_retry_seconds`, and `sync`, `index` and `rebuild` run while such servers are up. With several MCP hosts on one machine, a single server that could not read the Mail store used to hold the lock for as long as it lived, and the index stopped updating for every other instance. (#130, #122)
- **`sync`, `index` and `rebuild` name the process holding the lock** when they give up waiting for it. They exit with status 1 in that case, now covered by tests. (#133)
- **`search(scope="attachments")` matches every term.** `"budget xlsx"` finds filenames containing both words in any order, where the whole query had to appear as one substring.
- **`get_email_attachment()` ignores case and repeated spaces in `filename`**, and a name that matches nothing raises an error listing the attachments the email has.
- **The file watcher records the sync time** each time it applies a change, so `Last sync` in `apple-mail-mcp status` follows a watching server. `status` shows the stale-index warning only when no process holds the writer lock.

### Fixed

- **`serve` names the repair when fastmcp cannot be imported.** An in-place `pip install -U` or `pipx upgrade` from an environment holding fastmcp 3.2 or older leaves the `fastmcp/` directory without most of its files: fastmcp 3.3 moved the code to `fastmcp-slim`, and pip deletes the files the two distributions share when it removes the old one. The server exited with `ImportError: cannot import name 'FastMCP' from 'fastmcp' (unknown location)`, after it had already taken the index writer lock. It now checks before touching the index, prints the two commands that repair the environment (`pipx reinstall apple-mail-mcp`, or `pip install --force-reinstall apple-mail-mcp`), and exits with status 1. Fresh installs and `uvx` are unaffected. See [Troubleshooting](docs/troubleshooting.md#server-wont-start-after-pip-or-pipx-upgrade).
- **`No module named '_strptime'` and `No module named 'concurrent.futures.thread'` from a long-running server.** Python loads both on first use, which failed once an upgrade had replaced the interpreter's files under the running process. The server loads them at startup.
- **Index reads no longer fail when the account-name lookup can't reach Mail.app.** With Mail.app not running, or Automation permission denied, `search()`, `get_email()` and the attachment and link tools raised a JXA error although they only needed the index. They now answer and show account ids in place of names, and the lookup is retried every five minutes. When `APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS` is set the tools still raise in that situation: hidden accounts are filtered by an id only Mail.app can supply. By singhgm. (#121)
- **A message is re-read when Mail renames its file.** Mail keeps a partially downloaded message as `NNN.partial.emlx` and renames it to `NNN.emlx` once the rest arrives. The sync followed the new path without re-reading it, so the indexed body and attachments stayed those of the partial download. The file watcher could drop the message from the index until the next restart, because the rename arrives as a delete and an add in no guaranteed order. Both now re-read the renamed file.
- **Raw 8-bit bytes in `Subject`, `From`, `Reply-To`, `To` and `Cc` are decoded as UTF-8.** They were rendered as one U+FFFD per byte, so an emoji in a subject became four replacement characters in the index and in `get_email()`. Encoded words in the same header are still decoded, including a character split across two words. Rows already in the index keep the old text until `apple-mail-mcp rebuild`. By barisabaci. (#135)
- **One unparseable `.emlx` no longer aborts the whole background sync.** `sync_from_disk()`'s new-message loop caught a narrower set of exceptions than `build_from_disk()`, so a single pre-2010 message with a raw non-ASCII byte in its `Date:` header (`'Header' object has no attribute 'split'`), or a `From:` encoded-word with invalid base64 (`HeaderParseError`), stopped every startup sync while `apple-mail-mcp index` skipped the same file — the index silently froze at build time. Worse, the aborted sync never rolled back, so its connection sat inside the open transaction for the life of the process and every other writer (CLI `index`/`rebuild`, a second server instance) got `database is locked` until a restart. `parse_emlx()` now raises a typed `EmlxParseError` (original exception as `cause`) instead of swallowing read errors, so the sync loop and the watcher record each file they could not parse in the dead-letter queue and carry on (a missing or not-.emlx-shaped file still returns `None`, and the plist footer stays best-effort); `sync_from_disk()` rolls back its SQLite transaction on any exception before propagating it (the process-level advisory writer lock is a separate mechanism and is unaffected); and the two header shapes above parse through — undecodable header values are coerced to text, a bad encoded-word falls back to the raw header like the existing `UnicodeDecodeError` branch, and a `Date:` the stdlib rejects defers to the plist's `date-received` before keeping the raw text. By ha1des. (#125)

## [0.5.1] - 2026-11-16

### Added

- **`get_email()` returns `to` and `cc`.** Each is a list of `{name, address}`, from every read strategy: the disk path parses the To/Cc MIME headers (repeated headers merged, RFC 2047 names decoded), and the JXA paths read them from Mail.app, returning `[]` if Mail cannot resolve them. Bcc is left out; it is absent on received mail. By itsbrex. (#129)
- **Every tool declares MCP tool annotations**, so clients and gateways can classify a tool without guessing from its name: `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`, `openWorldHint=true`. The hints are advisory and sit alongside the read-only and hidden-account gates. By itsbrex. (#129)

### Changed

- **Highlighted search ranks first and highlights only the returned page.** SQLite evaluated FTS5 `highlight()`/`snippet()` for every matching row before `LIMIT` pruned them, so a broad term re-tokenized most of the index on each call. Rows, order and scores are unchanged; broad-term searches measured 1.9–2.1 s now take 0.4–0.7 s, typical terms run 2–6x faster. By itsbrex. (#117)
- **CLI commands start without importing fastmcp.** The server builds its FastMCP instance on first run, which takes importing it for a CLI command from about 2.0 s to 0.25 s. `get_email()` also skips the Mail.app account lookup when there is no account hint and no exclusions configured (about 250 ms cold). By itsbrex. (#117)
- **fastmcp ≥ 3.4.7 is required** (was ≥ 3.0.0b1). The lock moves starlette from 0.52 to 1.6 with it; if you pin starlette yourself alongside this package, 1.x is what resolves. (#118)
- **`ty` type-checks `src/` in CI**, pinned to 0.0.73, and CI installs with `uv sync --locked` so a `pyproject.toml` change that leaves `uv.lock` behind fails the build. (#118)

### Fixed

- **Messages with no usable `Date` header get their received date from the `.emlx` plist.** The fallback read `datetime.UTC` off the `datetime` class, where it does not exist; the `AttributeError` was swallowed by the best-effort plist handler, so those messages were indexed with an empty date. The fallback uses the module-level `UTC`, with a regression test. Found by itsbrex while making the type checker a gate. (#118)
- **The index build no longer carries a dead Envelope Index overlay.** `scan_all_emails()` tried to read Apple's Envelope Index for per-message metadata, but looked one directory above where Mail keeps it, so the lookup failed silently on every machine and the build always fell back to `.emlx` parsing. Had the path been correct, the overlay would have produced timestamps 31 years in the future, `imap:` as the account name, percent-encoded mailbox names, and integer row ids as subject and sender — and the next sync, which derives identity from the file path, would have deleted and re-inserted every row to undo it. The overlay and its helpers are removed; the build parses `.emlx` files alone, and `envelope_direct.py` remains the single Envelope Index reader, serving `get_emails()`. Diagnosis by InfiniteSemicolon. (#127)

## [0.5.0] - 2026-09-12

### Added

- **Claude Code plugin and Claude Desktop bundle.** Two new install surfaces, both thin launchers around the released PyPI package rather than vendored copies: the repo doubles as a Claude Code plugin marketplace (`claude plugin marketplace add imdinu/apple-mail-mcp` then `claude plugin install apple-mail@imdinu`), and every GitHub Release now carries an `apple-mail-mcp-<version>.mcpb` that Claude Desktop installs with a double-click. The shared launcher (`plugin/start.sh`) resolves uvx → pipx → a private venv, and prepends the Homebrew and `~/.local/bin` paths that GUI-launched MCP hosts omit from their environment — the usual cause of "works in Terminal, fails in Desktop". Both surfaces share the same index as a manual install. (#114)

### Fixed

- **A denied disk read is reported as a permission problem, not a missing item.** Without Full Disk Access on the process running the server, `get_emails()` failed outright instead of cascading to its JXA fallback, `get_email_attachment()` reported an attachment that `get_email()` had just listed as "not found", and `get_email_links()` reported an email had no links. Root cause across all three: `PermissionError` is a sibling of `FileNotFoundError` under `OSError`, and the handlers written for "file missing" let a TCC denial walk past — on macOS, `stat()` on a protected file succeeds and only the read fails, which made this look like a data bug. `get_emails()` cascades again, and the attachment and link paths raise an actionable message naming Full Disk Access for the process that launches the server. `Path.exists()` pre-checks, which return `False` on `EACCES`, are replaced with `stat()` throughout `disk.py`. Diagnosis by matwhiting; `get_emails` fix by kznmd. (#109, #113, #126)
- **`search()` on an excluded account no longer has a distinguishable response shape.** An account hidden via `APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS` returned a bare `[]` where any other name — existing or not — got the `{"result": [], "hint": ...}` payload, and on index-required paths (`body`/`attachments` scopes, date filters, no index built) it returned `[]` where every other name raised. Both differences worked as an oracle: probe `search()` with candidate account names and the odd one out is a name the user deliberately hid. An excluded account now produces exactly the response a name that matches nothing would produce in the same state — same hints, same errors — while the backends still never touch it. The JXA-fallback guard for "every account is excluded" is aligned to the same shape. (#90)
- **A server started before its index exists now participates in single-writer locking.** `serve` only acquired the index writer lock when an index was already present, so a no-index server kept full index-writer status with no lock held — and its opportunistic writes (stale-entry cleanup, parse-failure records) could create a brand-new empty database file concurrently with an `apple-mail-mcp index` build that legitimately held the lock. The lock is now acquired unconditionally: a no-index server that loses it runs index-passive (it cannot create a competing database) and promotes automatically when the lock frees. (#106)
- **`search()` no longer reports an unusable index as an empty mailbox.** A missing index, an index containing 0 emails, and a genuine zero-match all returned the same `{"result": [], "hint": ...}` payload, and the hint suggested trying different keywords. That is good advice for a real no-match (#99) and actively misleading otherwise: it tells the calling model its vocabulary was wrong, so it rephrases and retries instead of diagnosing, and every retry produces the same empty result and the same hint. One user lost roughly four months of silently empty searches over an 18,232-message mailbox this way — `apple-mail-mcp status` would have said "no index" the whole time, but nothing on the search path ever looked. The zero-match hint is unchanged; the other two states now name the index path, the `apple-mail-mcp index` command, and the Full Disk Access prerequisite. Scopes that only the index can serve (`body`, `attachments`, and any `before`/`after` filter) raise with the same guidance rather than returning empty — `scope="body"` previously fell through to the JXA fallback, which searches subject and sender, and returned those matches labelled `matched_in: "body"`. An index that exists but cannot be opened now reports the access problem and its path instead of a bare "Search index error". (#110)
- **A background sync that cannot read your mail no longer reports "Index up to date".** `sync_updates()` catches a `PermissionError` from the Mail directory and returns 0 changes, which is indistinguishable from a clean sync — so a server whose launching process lacks Full Disk Access printed the healthy message on every startup while the index froze at its last good state. The manager now records *why* a sync returned nothing, and `serve` prints a one-time warning naming Full Disk Access (or a missing Mail directory) instead. Starting the server with no index at all also says so, rather than starting silently. The docs claimed the server "does not need Full Disk Access" — true for serving an existing index, not for keeping one current; corrected. (#110)

## [0.4.3] - 2026-07-30

### Fixed

- **Concurrent `--watch` instances no longer fight over the index.** Claude Desktop spawns every MCP server twice, and two instances running reconciliation plus a file watcher against the same database treated each other's writes as drift and reverted them in a ping-pong loop — 74 MB of WAL growth in 13 minutes and FTS queries blocked for minutes on the reporter's machine. `serve` now takes an advisory `flock` on `index.db.lock` before its background sync: the winner is the sole index writer, and every other instance runs index-passive (mail tools unaffected, no sync or watcher) while retrying the lock every `lock_retry_seconds` (default 180, env `APPLE_MAIL_LOCK_RETRY_SECONDS` / `[server] lock_retry_seconds`). The kernel releases the lock if the writer exits or crashes, so a survivor promotes automatically — no stale-lockfile cleanup. CLI `index` and `rebuild` wait up to 30s for the lock, then fail with instructions instead of racing a running server. (#106)

## [0.4.2] - 2026-07-02

### Added

- **`APPLE_MAIL_INDEX_EXCLUDE_ACCOUNTS` — hide entire accounts from the server.** A comma-separated env var (and `[index] exclude_accounts` TOML key) listing account *display names* (exact, case-sensitive, like `APPLE_MAIL_DEFAULT_ACCOUNT`) that should be invisible to the whole MCP server — not just skipped at index time. Excluded accounts are: never written to the index (`index`/`rebuild`/`--watch` skip them), filtered out of `search()` results (defense-in-depth for any stale rows), and gated out of the live tools — `list_accounts`, `list_mailboxes`, `get_emails`, and `get_email` all behave as if the account does not exist (empty results / "not found"), with no fall-through to JXA. `apple-mail-mcp status` and the `index://status` resource report the configured exclusions. Motivated by users with regulated-data accounts (e.g. PHI) on a shared machine who need a first-class way to keep an account out of LLM reach. Because account display names exist only via JXA (the index stores UUIDs), names are resolved to UUIDs with a single JXA call that runs *only* when exclusions are configured — the common no-exclusions path stays JXA-free. A configured name that matches no account is logged at WARNING and left unhidden, so typos fail loud rather than silently exposing mail. The `disk_email_count` stat (`status` / `index://status`) also skips excluded accounts (once resolved), so exclusions don't read as a fake index-coverage gap. **Known limitation:** `get_email()` called with a raw `message_id` and *no* account, for a message in an excluded account, can still be reached via the live JXA fallback (the account isn't known until the message is located). In practice the message id is undiscoverable through the (now-filtered) listing/search tools. (#90)

### Fixed

- **Clean "not found" errors instead of raw JXA noise.** A missing message id (`get_email`) and an unknown mailbox (`get_emails`) previously surfaced the underlying doubled-up JXA failure (`...Error: Error: Message not found... (-1728)` / `Can't get object. (-1728)`). These now return concise, model-friendly messages — `Message <id> not found.` and `Mailbox '<name>' not found in account '<account>'.` — while genuine failures (Mail.app down, permissions) still propagate intact. (#76)
- **`get_emails()` no longer returns `[]` for Gmail-backed accounts**: the Envelope Index fast path matched mailbox membership only via the `messages.mailbox` FK and a raw-name `LIKE` on the mailbox URL. Gmail accounts keep every message in `[Gmail]/All Mail`, with INBOX (and other label-backed mailbox) membership recorded only in the `labels` table, so INBOX queries matched zero rows and returned a silent empty list; mailbox names containing spaces or brackets ("Sent Mail", "All Mail") also never matched because URLs store percent-encoded paths. The fast path now resolves the requested mailbox to ROWIDs first (percent-decoding URLs, matching the full path or its bare final segment, case-insensitively) and treats a message as a member via either `messages.mailbox` or a `labels` row. An unknown mailbox raises the new `MailboxNotFoundError` and falls back to JXA instead of masquerading as an empty mailbox. Two adjacent silent-scoping holes are closed in the same path: an unresolvable account name now falls back to JXA instead of silently querying every account, and an unspecified account scopes to the first account (matching the documented default and the JXA path) instead of all of them. (#102)

## [0.4.1] - 2026-06-12

### Fixed

- **Watcher transaction discipline** — `_process_pending()` ran deletes and adds inside one implicit transaction with a single commit and no rollback on `sqlite3.Error`. Python's `sqlite3` holds an implicit transaction open until commit/rollback, so a mid-batch failure left partial work pending that the *next* batch's commit would silently persist. Deletes and adds now commit as separate transactions, each rolling back on failure. Both `watcher.py` and `sync.py` also switch from a separate `SELECT last_insert_rowid()` statement to `cursor.lastrowid`, which can't be invalidated by interleaved statements. (#95)
- **Inline images without a MIME filename are now indexed and retrievable** — `multipart/related` HTML email (newsletters, marketing, rich-formatted business mail) embeds images as inline parts with a `Content-ID` and no filename. `_extract_attachments` dropped them, so `attachment_count` read 0 and the parts were unreachable. Such parts now get a synthetic `inline_<cid>.<ext>` filename derived from the sanitized Content-ID plus a mime-type extension; `get_attachment_content` derives the same name, so the advertised filename retrieves the bytes. (#86)
- **Input validation at the MCP tool boundary** — `limit`/`offset` are clamped (negative `LIMIT` means *unlimited* in SQLite; oversized limits push entire result sets into the model's context — ceiling is 200), `before`/`after` must be canonical zero-padded `YYYY-MM-DD` (malformed dates previously flowed into SQL string comparisons and silently returned wrong results; the explicit `ValueError` lets the calling model self-correct), and the `APPLE_MAIL_STRATEGY3_*` env vars are clamped to sane ranges. (#96)

### Performance

- **`_flush_batch` no longer issues one SELECT per attachment-bearing email** — rows with attachments insert individually via `cursor.lastrowid` (`INSERT OR REPLACE` always yields a fresh rowid); the attachment-free majority keeps the `executemany` fast path. Removes hundreds of redundant queries per batch during full index builds. (#97)

### Changed

- **CI now runs the test suite** — `lint.yml` previously ran only ruff; the suite ran exclusively on the maintainer's machine. A new job runs pytest on `macos-latest` across Python 3.11/3.12/3.13. (#94)
- **`tests/test_v016.py` split by feature** — the version-named regression dump's 9 classes moved to `test_watcher.py`, `test_disk.py`, `test_server.py`, and `test_cli_profile.py`. Also adds the suite's first real-file SQLite contention test (the shared fixtures use `:memory:`, which never locks). (#98)
- **`search()` docstring documents the empty-result shape** — the deliberate `{"result": [], "hint": ...}` dict on zero matches is now described in the Returns section. (#99)

## [0.4.0] - 2026-05-28

### Performance

- **`list_accounts()` and `get_emails()` now skip the AppleScript round-trip on the fast path** — both tools previously spawned `osascript` for every call, paying the JXA IPC ceiling (~150ms and ~1.2s respectively on a ~73K-message mailbox). `list_accounts()` now serves from the existing `AccountMap` cache (5-minute TTL) when warm — repeat calls within a session drop from ~150ms to ~1ms. `get_emails()` reads Apple's Envelope Index SQLite directly (the same `~/Library/Mail/V*/MailData/Envelope Index` that BastianZim, rusty, and pl-lyfx query), joining through the `subjects` and `addresses` lookup tables to materialize text columns — every filter (`all`, `unread`, `flagged`, `today`, `last_7_days`, `this_week`) is served from direct integer columns on `messages` without any JXA fallback for live state. Measured 75–250× speedup on a ~73K-message mailbox: list_accounts 153ms→~2ms (warm), get_emails 1247ms→~5ms. Both tools cascade to the existing JXA path automatically if the Envelope Index isn't accessible (schema mismatch, missing file, restrictive permissions), preserving correctness on any Mail.app build. New module `index/envelope_direct.py` with 22 unit tests; `index/accounts.py` gains `reset()` and `get_cached_accounts()` for the cache path and test isolation.

### Added

- **TOML configuration file at `~/.apple-mail-mcp/config.toml`** — every existing `APPLE_MAIL_*` env var now has a sibling key in a structured TOML file. Resolution order is CLI flag > environment variable > file value > built-in default, so existing env-only deployments keep working unchanged. The file is for durable user policy (default account/mailbox, index scope, read-only) that's awkward to maintain across multiple MCP client configs — set it once in `config.toml` instead of pasting the same `env: {}` block into Claude Desktop + Cursor + Cline. Schema is versioned (`config_version = 1`) and validated with file-path context: bad keys, wrong types, negative values, version mismatches, and a subtle bool-in-int-slot trap all fail loud rather than silently degrading. The "empty list = explicit empty, not default" semantics are intentional and tested — `exclude_mailboxes = []` means "no exclusions" rather than falling back to the `{"Drafts"}` default. New `tomllib`-based loader (stdlib in 3.11+) with no added runtime dependency. 33 new tests in `tests/test_config.py` cover the precedence semantics across all four layers.
- **`apple-mail-mcp init` CLI command** — writes a heavily-commented `config.toml` template to `~/.apple-mail-mcp/`. Every available key is documented inline alongside its matching env var; all values are commented out so the template preserves current defaults and users opt in by uncommenting. The file is written with `0o600` permissions, matching the project's existing posture for `index.db` and the attachment cache. `--force` overrides an existing file. A roundtrip test loads the template back through the validator on every run, catching any drift between the schema and the documentation before it reaches a user.
- **Read-only mode is now enforced at MCP tool boundaries (#80)** — `_ensure_writable()` helper in `server.py` raises `PermissionError` when read-only is active (via env, TOML key, or `apple-mail-mcp serve -r`). Future write tools must call this as their first line. An AST-based regression test in `tests/test_server.py` scans `server.py` for `@mcp.tool` functions whose names start with write-implying prefixes (`mark_`, `move_`, `send_`, `reply_`, `forward_`, `delete_`, `create_`, `update_`, `set_`, `archive_`, `trash_`, `flag_`, `unflag_`) and asserts each one calls the guard. Passes vacuously today (no write tools exist), fires the moment a contributor forgets the check on a future write tool. The flag was decorative before; the infrastructure now in place keeps it honest as the write-ops cluster (#22, #23, #24, #64, #65) lands.

### Documentation

- **`docs/configuration.md`** restructured around TOML-first with env vars as overrides. New "Precedence" section documents the CLI > env > file > default order, and the env-var table gains a matching TOML-key column.
- **`CLAUDE.md` Configuration section** updated with the new precedence model, matching TOML key column, empty-list semantics note, and #80 enforcement pointer. `apple-mail-mcp init` added to the CLI Commands list.
- **README** gains a brief "Configure (Optional)" subsection pointing to `apple-mail-mcp init` and the configuration docs.

## [0.3.3] - 2026-05-14

### Fixed

- **External-attachment lookup for nested MIME parts** — Apple Mail stores externally-referenced attachments under `Attachments/<msg_id>/<part>/` where `<part>` is an RFC-style MIME part number. Top-level parts use flat integers (`2/`), but nested parts (common in forwarded emails: `multipart/mixed > multipart/mixed > application/pdf`) use dot notation (`2.2/`, `1.16/`, etc.). The previous implementation tracked a flat attachment counter and routed every lookup to a top-level subdir, so any nested attachment came back as `size: 0` from `parse_emlx()` and `None` from `get_attachment_content()`. New `_mime_part_numbers()` helper walks the MIME tree and builds an `id(part) → "2.2"` map; `_extract_attachments()`, `get_attachment_content()`, and `_find_external_attachment()` now use real part numbers instead of the flat counter. Scoped check against a real ~72K-message mailbox: 4,063 dot-notation subdirs (~18% of all attachments) were affected; flat-attachment behavior is preserved (regression test included). Thanks to @scottwb for the fix and tests. (#85)
- **Hardened `_mime_part_numbers` lookup fallback** — `_extract_attachments` and `get_attachment_content` used `part_numbers.get(id(part), "")` to resolve the MIME part number for the external-attachment subdir lookup. An empty-string fallback would silently collapse the `Path / "<subdir>"` join to the attachments root directory (`Path("/x") / "" == Path("/x")`), potentially returning a wrong file via the single-file-in-dir fallback in `_find_external_attachment`. Both call sites now check for a missing part number explicitly and skip the external lookup rather than misroute. Defensive — doesn't trigger today (the helper covers every leaf part), but locks in the invariant for future refactors. Two new regression tests in `TestMimePartNumbersFallback`.

### Security

- **Attachment cache files are now chmod'd to `0o600`** — `get_email_attachment` and `get_attachment` write extracted attachment content to `~/.apple-mail-mcp/attachments/<random>/<filename>`. The cache directory was already `0o700`, but the file itself inherited the user's umask (typically `0o644`). On single-user installs this is moot, but on shared hosts (CI runners, multi-user dev VMs, lab machines) other local users could read the cached attachment content before the 24-hour cleanup. The file is now explicitly `chmod`'d to `0o600` immediately after write, matching the existing `0o600` posture documented for the index database. New regression test in `TestGetAttachment`. (#79)

### Changed

- **CI workflows opt into Node 24 ahead of the forced cutover** — `lint.yml` and `release.yml` now set `FORCE_JAVASCRIPT_ACTIONS_TO_NODE24: true` at the workflow level. GitHub will force all JavaScript actions to Node 24 by default on June 2nd, 2026, and remove Node 20 from runners on September 16th, 2026. Opting in now silences the deprecation warning that appears on every Actions run today and verifies our pinned action versions (`actions/checkout@v4`, `astral-sh/setup-uv@v5`, `actions/upload-artifact@v4`, `actions/download-artifact@v4`, `pypa/gh-action-pypi-publish@release/v1`) work correctly on the newer runtime well before it becomes mandatory.

## [0.3.2] - 2026-05-10

### Added

- **`--profile PATH` flag on `index` and `rebuild`** — wraps the operation in `cProfile` and writes a `pstats`-format dump to the given path. Stdlib-only (no new runtime dependencies). Intended for users diagnosing slow indexing on their own data and for sharing actionable performance traces in bug reports. Documented in `docs/profiling.md` along with recommended visualizers (`flameprof` for flame charts, `gprof2dot` for call graphs, `snakeviz` for interactive exploration). Surfaced in response to community feedback on #60 — wall-clock invariance at 100k+ mailbox scale was hard to diagnose without a contributor-friendly profiling path. Open follow-up tracked in #84 (sync inventory walk dominates wall-clock at >100k mailboxes) — large-mailbox contributors are explicitly asked to share `--profile` dumps there. `flameprof>=0.4` added to the `dev` dependency group so contributors get a flame-chart renderer on `uv sync`.
- **`docs/profiling.md`** — methodology page covering when to profile, how to capture, how to read the two halves of a flame chart (cumulative vs self-time), and what patterns in a profile signal which optimization strategies. Includes a reference breakdown from a real ~60k-message mailbox showing balanced overhead across the parse pipeline (no single dominant bottleneck on this dataset). Wired into the mkdocs nav.

### Fixed

- **`index://status` resource no longer walks the disk on every call** — `IndexManager.get_stats()` now caches `disk_email_count` with a 60-second TTL via a new `_get_disk_email_count_cached()` helper. Previously, every read of the `index://status` MCP resource triggered a full `get_disk_inventory()` filesystem walk under `~/Library/Mail/V*/`, which is O(N files) and would dominate response latency for clients polling the resource on a tight loop. The cache is automatically invalidated at the end of `build_from_disk()` and `sync_updates()` so the next status call after a sync reflects truth. Failures (`PermissionError`, `FileNotFoundError`) are deliberately *not* cached so subsequent calls retry in case Full Disk Access has since been granted. New public `invalidate_disk_count_cache()` method for callers that need to force a fresh read. (#78)
- **Memory allocation in `_estimate_attachment_size`** — replaced chained `raw.replace("\n", "").replace("\r", "").replace(" ", "")` with `str.count()` (allocation-free) followed by a bounded trailing-padding scan. Verified via `tracemalloc` on a 19.3 MB base64 payload: peak allocation drops from **38.4 MB → 19.3 MB** (2x reduction; new impl peak equals input size, allocating nothing additional). The original issue's "80 MB" estimate assumed all three `.replace()` calls would each allocate a full copy, but CPython short-circuits `str.replace` when no replacements occur — so the realistic peak is 2x not 4x. Still real, still GC-pressure-inducing during bulk indexing of attachment-heavy mailboxes. The fix preserves exact semantics — including the padding subtraction that the originally-proposed Option B (`int(len(raw) * 0.75)`) would have lost — verified by the existing `test_base64_size_estimation` test plus a new whitespace-heavy regression test. (#81)

## [0.3.1] - 2026-05-08

### Changed

- **`APPLE_MAIL_INDEX_MAX_EMAILS` is now uncapped by default** — the per-mailbox ceiling that silently truncated large mailboxes at 5000 messages is gone. The env var still works as an opt-in ceiling for users who want to bound disk/memory usage; setting it to an integer enforces the same per-mailbox limit as before. `get_index_max_emails()` returns `int | None` and all consumers (sync, build_from_disk, get_stats) treat `None` as no cap. The 5000 default predated disk-first sync (when JXA timed out at 60s and 5000 was the realistic indexable count); the bottleneck has long since moved, and the silent default no longer matched the README's "full-coverage body search" claim. Existing indexes built under the old default will *not* automatically backfill older messages — run `apple-mail-mcp rebuild` to re-index without the cap.
- **`apple-mail-mcp status` surfaces capped mailboxes** — when `APPLE_MAIL_INDEX_MAX_EMAILS` is set and any mailbox is at the ceiling, `status` now prints a "Capped: N mailbox(es)" line with a hint to raise or unset the env var. Previously this state was only visible via the `index://status` MCP resource.

### Documentation

- **Removed the "Migrating from apple-mcp?" README section** — the `supermemoryai/apple-mcp` migration table was kept for compatibility framing during the early v0.x cycle. The reference is no longer load-bearing for new users; dropping it tightens the README without losing information that's still findable in v0.3.0 release notes if needed.

## [0.3.0] - 2026-05-07

### Fixed

- **Watcher race during `build_from_disk()`** — in `IndexManager.build_from_disk` the FTS5 sync triggers were dropped for the bulk-insert pass and recreated *after* `rebuild_fts_index()`. Any concurrent INSERT (file watcher, separate process holding `--watch`) that landed between the FTS rebuild and the trigger recreation entered `emails` but never reached `emails_fts`, leaving the row permanently unsearchable. The trigger recreation now happens *before* the FTS rebuild — concurrent inserts during the rebuild fire the recreated trigger, and the rebuild itself re-syncs everything in `emails`, double-covering the window. (Surfaced via Gemini code review.)
- **Stale FTS5 entry auto-cleanup** — when `get_email()` Strategy 0 finds an indexed `.emlx` path that no longer exists on disk (the message was deleted or moved between syncs), the dead row is now removed from the index and a clear `"deleted or moved"` error is returned. Previously the cascade fell through to Strategy 3 and timed out (~1.3% of `get_email` calls in observed traffic). Adds `IndexManager.delete_email()` primitive. (#74)
- **Dead letter queue for `.emlx` parse failures** — files that fail to parse in the watcher or disk-sync paths are now recorded in a new `failed_index_jobs` table (path, account, mailbox, error type/message, first/last seen, attempt count). Previously such failures were swallowed silently after the v0.1.8 watcher hardening. Successful re-parses automatically clear the entry. Surfaced in `apple-mail-mcp status` and the `index://status` resource via a new `failed_jobs_count`. Schema bumped to v5 with a forward-only migration. (#58)
- **DLQ write failures now log at ERROR level** — when the `failed_index_jobs` INSERT itself fails (disk full, DB corruption, schema mismatch), both the watcher and disk-sync paths now log at ERROR with diagnostic context instead of swallowing silently (sync) or emitting WARNING (watcher). Surfaces operationally-significant failure modes that were previously invisible. (#77)

### Changed

- **`cyclopts` constraint relaxed to stable** — was `>=5.0.0a1` (pre-release), now `>=4.10`. Removes the need for `--prerelease=allow` in `claude_desktop_config.json` and other install configs. No API changes; the cyclopts surface used by `cli.py` is identical between 4.x and 5.x. (#75)
- **HTML stripping during indexing now uses selectolax** (lexbor C parser) for ~5x faster `_strip_html()` on realistic email HTML (5-25 KB body parts). BeautifulSoup is kept as a fallback if selectolax raises or fails to import. All existing XSS-bypass tests pass under both paths. New `selectolax>=0.4.8` dependency. (#59)
- **`sync_from_disk()` now uses a SQL temp table for diffing** instead of materializing the full disk and DB inventories as Python dicts. Memory at sync time stays flat (~2-3 MB delta) regardless of mailbox size; previously the dicts grew linearly to ~116 MB at 200K emails. Time cost is ~1.8x (sub-second even at 200K). Adds `iter_disk_inventory()` streaming variant of `get_disk_inventory()` in `disk.py`. All existing sync tests pass — behavior is preserved (added/deleted/moved counts, mtime sort, per-mailbox cap). (#60)

### Added

- **`index://status` MCP resource** — read-only JSON snapshot of the FTS5 search index (counts, size, last sync, staleness). Lets MCP clients assess index health without invoking a tool. (#12)
- **Benchmark suite expansion + refresh** — added `sweetrb/apple-mail-mcp` (TypeScript, AppleScript-based, 40+ tools, npm) and `BastianZim/apple-mail-mcp` (Python, reads Envelope Index SQLite + `.emlx` directly, no AppleScript) to the competitor list, then re-ran the full sweep on a 72K-message mailbox. Charts and the benchmarks doc are refreshed; positioning copy updated to reflect that the FTS5 differentiator is now precisely "full-coverage body search" — BastianZim implements a body parameter but caps live-scanning at the 5000 most recent messages (silent miss on older mail). Per-scenario charts now mark BastianZim as "5K cap" in the capability matrix and exclude it from the body-search bar chart so the comparison stays apples-to-apples.
- **`server.json` declares `runtimeHint: "uvx"`** — spec-compliant signal to MCP registries that the canonical launch command is `uvx apple-mail-mcp`. No effect on existing clients that already invoke the package directly.

### Documentation

- **Discovery descriptions refreshed** — `pyproject.toml`, `server.json`, and `mkdocs.yml` all now describe the project as "Apple Mail MCP server with full-coverage FTS5 body search. Reliable on large mailboxes where AppleScript-based servers timeout." Replaces the older "the only one that works reliably" wording, which the v0.3.0 bench refresh showed was no longer uniquely ours (BastianZim also handles large mailboxes — just with a 5000-message body-search cap).
- **Schema-version references updated to v5** across `CLAUDE.md`, `docs/architecture.md`, and `docs/search.md`.
- **New documentation sections** for the `index://status` MCP resource (`CLAUDE.md`, `docs/architecture.md`, `docs/tools.md`) and the `failed_index_jobs` DLQ (`docs/search.md`, `docs/troubleshooting.md`).

## [0.2.2] - 2026-04-13

### Added

- **Mailbox name alias resolution** — JXA `getMailbox()` now resolves common cross-provider aliases (e.g., `Sent Messages` → `Sent Items` on Outlook, `Trash` → `Deleted Items`) and falls back to case-insensitive matching. (#73)
- **Configurable Strategy 3 timeout** — Strategy 3 (iterate-all-mailboxes fallback in `get_email`) now exposes `APPLE_MAIL_STRATEGY3_TIMEOUT` and `APPLE_MAIL_STRATEGY3_MAX_MAILBOXES` environment variables.

### Fixed

- **Bare wildcard `*` query** — no longer crashes FTS5 with a syntax error. (#72)

### Tests

- Added watcher tests for noisy events, nested mbox, V11 directory layouts, and pending-changes limits.
- Added corrupt `.emlx` parser tests (bad byte counts, truncated content, empty files, missing newline). +10 tests; total 325 passing.

## [0.2.1] - 2026-04-05

### Added

- **Search pagination** — new `offset` parameter on `search()` for paginated results. Use with `limit` to page through large result sets. (#8)
- **Status command completeness** — `apple-mail-mcp status` now reports attachment count, disk email count, and index coverage percentage. (#43)

### Changed

- **Strategy 3 JXA moved to builders.py** — the inline JXA script for iterating all mailboxes is now a `GetEmailBuilder` class, consistent with the existing builder pattern. (#56)

### Fixed

- **Case-insensitive attachment filename matching** — `get_email_attachment` now matches filenames regardless of case or whitespace, fixing failures when LLM clients re-serialize filenames with minor differences. (#71)

## [0.2.0] - 2026-04-01

### Added

- **Date-range filtering for search** — new `before` and `after` parameters (YYYY-MM-DD) on `search()`. Filter results by date across all scopes including attachments. (#9)
- **Highlighted search results** — new `highlight` parameter on `search()`. When enabled, matched terms are wrapped in `**markers**` in subject and content_snippet using FTS5 `highlight()` and `snippet()`. (#11)
- **`get_email_links()` tool** — extracts hyperlinks from an email's HTML content. Replaces the links mode of `get_attachment()`. (#55)
- **`get_email_attachment()` tool** — extracts a named file attachment and saves to disk. Replaces the attachment mode of `get_attachment()`. (#55)
- **CLI wrappers** — all MCP tools now accessible as CLI commands: `search`, `read`, `emails`, `accounts`, `mailboxes`, `extract`. Output JSON to stdout. (#61)
- **Skill generator** — `apple-mail-mcp integrate claude` generates a Claude Code skill file for CLI-based email access. (#62)
- **`--read-only` server flag** — `apple-mail-mcp serve --read-only` (or `APPLE_MAIL_READ_ONLY=true`) prepares for v0.3.0 write operations. (#63)
- **Dynamic Mail version detection** — auto-detects the highest `V*` directory under `~/Library/Mail/` instead of hardcoding `V10`. (#57)

### Changed

- **`get_attachment()` deprecated** — still registered for backwards compatibility, but delegates to `get_email_links()` or `get_email_attachment()`. Will be removed in v0.3.0.

### Fixed (from v0.1.8)

- **Watcher crash on file add** — `parse_emlx()` exceptions beyond `OSError`/`ValueError`/`UnicodeDecodeError` (e.g. malformed plist, missing headers) no longer kill the watcher thread. The watcher now skips unparseable files and continues processing.
- **Attachment cache leak** — `_cleanup_old_attachments()` is now called automatically when extracting attachments, preventing unbounded disk usage from cached files.
- **Attachment cache permissions** — cache directory is now created with `0o700` permissions to protect sensitive email attachment content.
- **Empty search error messages** — search index errors (corrupt DB, SQLite issues) now return actionable error messages instead of empty strings. Suggests `apple-mail-mcp rebuild` when the index is broken.
- **Misleading get_email timeout message** — when `get_email` times out, the error now checks whether account/mailbox were already provided and gives context-appropriate advice instead of always saying "Provide account/mailbox".
- **Renamed `this_week` filter to `last_7_days`** — `this_week` kept as alias for backwards compatibility. (#49)
- **`search_fts_highlight()` bugs** — fixed missing account/mailbox/exclude_mailboxes filters, integer row indexing, and missing FTS5 retry logic.
- **Case-sensitive mailbox filtering** — `search(mailbox="INBOX")` now matches `Inbox`, `inbox`, etc. Previously returned zero results on case mismatch. (#67)
- **Updated patrickfreyer benchmark config** and added `rusty_apple_mail_mcp` to benchmarks.

## [0.1.7] - 2026-03-11

### Added

- **Strategy 0 (disk read) for `get_email()`** — reads email content directly from `.emlx` files on disk, bypassing JXA/Apple Events entirely. Fastest path when the search index is available. Falls through to JXA strategies on failure. (Thanks to @vkostakos for the initial implementation in PR #53)
- Extracts read/flagged status from `.emlx` plist footer flags bitmask
- Extracts `date_sent`, `reply_to`, `Message-ID` from MIME headers for full schema parity
- `get_email` benchmark scenario with dynamic message ID discovery
- `CONTRIBUTING.md` for new contributors
- This changelog

### Fixed

- `date_received` now uses the `Received` header (delivery time) instead of `Date` header (composition time). Previously both `date_received` and `date_sent` were identical. Run `apple-mail-mcp rebuild` after upgrading to fix historical emails.

### Changed

- Updated project messaging across all descriptions to reflect disk-first architecture
- Re-ran competitive benchmarks with new `get_email` scenario
- Updated all docs, descriptions, and online listings for v0.1.7

## [0.1.6] - 2026-03-08

### Changed

- Hardened benchmark harness with error detection, probe screening, and crash guards
- Updated documentation and charts with corrected benchmark results
- Bumped `server.json` to 0.1.6

## [0.1.5] - 2026-03-06

### Added

- External attachment support (reads from `.mbox` sibling directories)
- Scan hardening for corrupt/oversized `.emlx` files
- Mailbox cap documentation and warnings

### Fixed

- Guard external attachment reads against oversized files
- Path traversal guard for attachment extraction

## [0.1.4] - 2026-03-04

### Fixed

- `.partial.emlx` file indexing
- Public API exports
- Attachment fidelity in parsed results
- Scan resilience for edge cases

## [0.1.3] - 2026-03-02

### Added

- Attachment support with FTS5 sanitizer rewrite
- 3-strategy `get_email()` cascade (specified mailbox, index lookup, iterate all)
- Schema v4 with `attachments` table

### Fixed

- Strategy 2 over-scoping by defaults
- Race-safe mtime sort
- FK pragma, `message_id` scoping, `exclude_mailboxes`

## [0.1.2] - 2026-02-28

### Added

- MCP Registry manifest (`server.json`)

### Fixed

- FTS5 search now respects account/mailbox filters (#4)
- FTS5 mailbox filter regression
- Async lock to prevent concurrent `ensure_loaded()` races

## [0.1.1] - 2026-02-25

### Added

- Documentation site (GitHub Pages)
- Competitive benchmarking suite against 7 Apple Mail MCP servers

## [0.1.0] - 2026-02-22

### Added

- Initial release
- Fast MCP server for Apple Mail with batch JXA (87x faster than naive iteration)
- FTS5 search index (700-3500x faster body search)
- 6 MCP tools: `list_accounts`, `list_mailboxes`, `get_emails`, `get_email`, `search`, `get_attachment`
- Disk-based sync for index building
- Real-time file watcher for index updates

[0.3.2]: https://github.com/imdinu/apple-mail-mcp/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/imdinu/apple-mail-mcp/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/imdinu/apple-mail-mcp/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/imdinu/apple-mail-mcp/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/imdinu/apple-mail-mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.8...v0.2.0
[0.1.8]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.7...v0.1.8
[0.1.7]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.6...v0.1.7
[0.1.6]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.5...v0.1.6
[0.1.5]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/imdinu/apple-mail-mcp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/imdinu/apple-mail-mcp/releases/tag/v0.1.0
