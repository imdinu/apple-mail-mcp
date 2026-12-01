# Troubleshooting

Common issues and their solutions.

## Full Disk Access

**Symptom:** `apple-mail-mcp index` fails with permission errors, or the index has 0 emails.

**Cause:** The indexer reads `.emlx` files from `~/Library/Mail/V10/`, which macOS protects.

**Fix:**

1. Open **System Settings**
2. Go to **Privacy & Security → Full Disk Access**
3. Add and enable your terminal app (Terminal.app, iTerm2, Warp, etc.)
4. **Restart your terminal** (required for changes to take effect)

!!! note
    The MCP server does **not** need Full Disk Access to *serve* an existing index — searches keep working. It does need it to *update* one: the background sync reads `.emlx` files from `~/Library/Mail/`, the same protected location the indexer reads. If the process that launches the server (your MCP client, not your terminal) lacks FDA, the sync reads nothing and the index freezes at its last successful state, going quietly stale while search still answers.

    As of 0.5.0 the server prints a warning at startup when this happens, instead of reporting "Index up to date". If you see it, grant Full Disk Access to the app that launches the server and restart it.

## Empty Search Results

**Symptom:** `search()` returns no results for queries you know should match.

!!! tip "Read the hint text"
    As of 0.5.0, an empty result explains *which* of these it is. If the hint names your index path and `apple-mail-mcp index`, the index is missing or empty and no rewording of the query will help. Only the generic "try fewer keywords" hint means the index searched your mail and genuinely found nothing.

**Possible causes:**

1. **No index built yet.** Run `apple-mail-mcp index --verbose` first. Without the index, only JXA-based search is available (limited to a single mailbox, subject and sender only — body text is not searched at all).

2. **Too many keywords.** FTS5 uses AND semantics — all terms must match. Use 2–3 specific keywords instead of full sentences.

    ```
    Bad:  "Can you find the email about the quarterly budget meeting?"
    Good: "quarterly budget"
    ```

3. **Index is stale.** Check with `apple-mail-mcp status`. If the index is old, run `apple-mail-mcp sync` or start the server with `--watch` for real-time updates. See [Index Not Updating](#index-not-updating) if it stays old.

4. **Mailbox excluded.** By default, `Drafts` is excluded from indexing. Check `APPLE_MAIL_INDEX_EXCLUDE_MAILBOXES` (env) or `[index] exclude_mailboxes` in `~/.apple-mail-mcp/config.toml`.

## Index Not Updating

**Symptom:** New mail shows up in `get_emails()` but not in `search()`, and `apple-mail-mcp status` reports a `Last sync` that is hours or days old.

`get_emails()` and `get_email()` read Mail's own data live. `search()` reads the index, which only moves when a process that can read `~/Library/Mail` syncs it. When the last sync is over an hour old and no server is watching, `search()` attaches a `note` with the last sync time to every answer.

Run `apple-mail-mcp status` from your terminal and read the last lines:

| `status` shows | Meaning | Fix |
|----------------|---------|-----|
| `Writer: none` and an old `Last sync` | No running server can sync. Each one either lacks Full Disk Access or runs without `--watch`. | Run `apple-mail-mcp sync` from a terminal with Full Disk Access, or grant Full Disk Access to the app that launches the server and restart it. |
| `Writer: pid N` | Process N watches the Mail store and applies each change as Mail writes it. `Last sync` is the last change it applied, so it is old when no mail has arrived. | Nothing. If a message is still missing from search, stop process N and run `apple-mail-mcp sync`. |
| `Mail store: not readable from this terminal` | This terminal lacks Full Disk Access, so `sync`, `index` and `rebuild` cannot run here. | Grant Full Disk Access to the terminal app and restart it. |

A server started inside `tmux` or `screen` can lack the Full Disk Access its terminal window has, because macOS may attribute file access to the multiplexer's own server process. Run `apple-mail-mcp status` inside the multiplexer: if it reports the Mail store as not readable, grant Full Disk Access to the multiplexer binary and restart it, or run `apple-mail-mcp sync` on a schedule from a process that has access.

## Startup Timeout (v0.1.5 and earlier)

**Symptom:** The MCP server hangs for 60+ seconds on startup, or times out entirely. Common with large mailboxes (100K+ emails).

**Cause:** In v0.1.5 and earlier, the startup sync was **blocking** — the server waited for the full index reconciliation before accepting tool calls.

**Fix:** Upgrade to v0.1.6+, which runs sync in a **background thread**. The server starts immediately and search results become available within seconds as the sync completes.

```bash
pipx upgrade apple-mail-mcp
```

## Attachment or Link Extraction Reports a Permission Problem

**Symptom:** `get_email()` lists an attachment, but `get_email_attachment()` (or `get_email_links()`) fails with a message about Full Disk Access.

**Cause:** Attachment content and links are read from the raw `.emlx` file on disk, which is protected by macOS. Attachment *metadata* comes from the index, so listing works without Full Disk Access while reading the file does not. On macOS the file's `stat()` succeeds and only the read is refused, which is why the server reports it explicitly as a permission problem rather than a missing file.

**Fix:** Grant Full Disk Access to the process that runs the server — the app that launches it (Claude Desktop, Claude Code), not your terminal — then restart the client. A plain "not found" message with no permission wording means the attachment genuinely isn't in that message.

## Server Won't Start After `pip` or `pipx` Upgrade

**Symptom:** The MCP client reports that the server closed the connection, and the server's stderr shows one of:

```
apple-mail-mcp cannot start: the fastmcp package in this environment is missing or incomplete
```

```
ImportError: cannot import name 'FastMCP' from 'fastmcp' (unknown location)
```

**Cause:** `apple-mail-mcp` requires fastmcp 3.4.7 or newer. From fastmcp 3.3 the code ships in the `fastmcp-slim` distribution, which installs into the same `fastmcp/` directory that the `fastmcp` distribution owned up to 3.2. When `pip install -U` or `pipx upgrade` crosses that boundary in an existing environment, pip writes the `fastmcp-slim` files and then uninstalls the old `fastmcp`, deleting the files the two share. The environment keeps a `fastmcp/` directory without its `__init__.py`. `pip check` reports no problem, because both distributions are recorded as installed.

Fresh installs, `uvx apple-mail-mcp` and `uv pip install -U` produce a complete environment.

**Fix:** reinstall into a clean environment.

```bash
pipx reinstall apple-mail-mcp
```

For a plain `pip` environment, reinstall the package and its dependencies in place:

```bash
python -m pip install --force-reinstall apple-mail-mcp
```

Then restart the MCP client so it launches the server again.

## Index Rebuild After Upgrade

**Symptom:** After upgrading, search returns unexpected results or `get_email_attachment()` doesn't work.

**Cause:** Schema changes between versions (e.g., v0.1.3 added attachment metadata in schema v4; v0.3.0 added the failed-parse DLQ in schema v5; schema v6 stores full paths for nested mailboxes). The upgrade is forward-only and runs with the first sync that can read `~/Library/Mail`: it clears the index and that sync re-indexes everything, so searches are incomplete until it finishes. Until such a sync runs, the index is served as it is. Run `apple-mail-mcp sync` from a terminal with Full Disk Access to do it at once.

**Fix:**

```bash
apple-mail-mcp rebuild
```

This drops and recreates the index from scratch.

## Config File Errors (v0.4.0+)

**Symptom:** The server refuses to start with an error like
`config.toml: TOML syntax error: ...`, `unknown key`,
`expected str`, or `unsupported config_version`.

**Cause:** `~/.apple-mail-mcp/config.toml` exists but doesn't validate
against the schema. The loader fails loud on syntax errors, unknown
keys (typos like `mailboxes` vs `mailbox`), type mismatches, and
unsupported `config_version` values — refusing to start beats
silently using degraded config.

**Fix:**

- Read the error message — it includes the file path and the
  specific key that failed.
- For a typo, correct it and restart the server.
- To start over from a clean template, overwrite the file:

    ```bash
    apple-mail-mcp init --force
    ```

    This writes a commented template documenting every available key.

- If you see `unsupported config_version`, your config was written
  by a newer version of the server than the one currently installed.
  Either upgrade `apple-mail-mcp` or hand-edit `config_version` back
  to your installed version's schema.

## Failed Parse Counter ("Failed parse: N (.emlx files in DLQ)")

**Symptom:** `apple-mail-mcp status` shows a non-zero `Failed parse:` line, or the `index://status` MCP resource reports `failed_jobs_count > 0`.

**Cause:** One or more `.emlx` files couldn't be parsed during sync or by the live watcher (corrupt content, unsupported MIME structure, disk read errors, etc.). They're recorded in the DLQ (`failed_index_jobs` table) so operators have visibility into what's missing from the index.

**Fix options:**

- **Wait for self-healing.** Successful re-parses clear DLQ entries automatically. If the cause was transient (Mail.app was mid-writing the file), the next watcher tick will resolve it.
- **Inspect the DLQ** to see error types:
  ```sql
  -- ~/.apple-mail-mcp/index.db
  SELECT emlx_path, error_type, error_message, attempt_count
  FROM failed_index_jobs
  ORDER BY last_seen DESC;
  ```
- **Force a retry** with `apple-mail-mcp sync --full`, which looks at every file again; entries that succeed are removed from the DLQ. A file is otherwise retried when its folder next changes.
- **DLQ writes themselves failing** (logged at `ERROR` level with `"DLQ write failed"`): indicates a deeper problem — disk full or DB corruption. Check disk space and SQLite integrity (`PRAGMA integrity_check;`).

## Skipped Files ("Skipped: N file(s) not indexed")

**Symptom:** `apple-mail-mcp status` shows a `Skipped:` line, or the `index://status` MCP resource reports `skipped_files_count > 0`.

**Cause:** The indexer passes over two kinds of file without treating them as errors: a message file larger than 25 MB, and a file that ends in `.emlx` but does not start with a byte count, so is not a message. Those messages are absent from search. Each is recorded with its reason:

```sql
-- ~/.apple-mail-mcp/index.db
SELECT emlx_path, error_message
FROM failed_index_jobs
WHERE error_type = 'EmlxSkipped';
```

**Fix:** None is needed for a file that is not a message. A message over 25 MB stays out of the index; open it in Mail, or read it with `get_email()`, which does not go through the index.

## Mail.app Not Running

**Symptom:** JXA-fallback tools (`list_mailboxes`, `get_email` cascade strategies 1–3, cold `list_accounts()` calls, and `get_emails()` when the Envelope Index path is unavailable) fail with AppleScript errors.

**Cause:** When the JXA fallback runs, Apple Mail must be running so `osascript` can communicate with it.

**Fix:** Open Mail.app. It can be minimized — it just needs to be running.

!!! tip
    As of 0.4, `list_accounts()` serves repeat calls from a cache (no JXA round-trip for ~5 min after the first call), and `get_emails()` reads Apple's Envelope Index SQLite directly when accessible (`~/Library/Mail/V*/MailData/Envelope Index`) — both work without Mail.app running. JXA only enters the picture on the cold `list_accounts()` call (to seed the account-name cache) and as a correctness fallback if the Envelope Index can't be read. FTS5-based search (`search()` with scope `all`, `subject`, `sender`, or `body`) also works fully offline since it queries the local SQLite index.

## `osascript` Errors

**Symptom:** Errors mentioning `osascript` or "script execution timed out."

**Possible causes:**

1. **Large mailbox.** Operations on mailboxes with thousands of messages can be slow via JXA. Use `limit` to restrict results:

    ```
    get_emails(limit=20)
    ```

2. **Mail.app is busy.** If Mail is syncing or processing rules, JXA calls may time out. Wait and retry.

3. **macOS permission prompt.** The first time `osascript` accesses Mail, macOS may show a permission dialog. Check for any pending prompts.
