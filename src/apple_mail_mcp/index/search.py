"""FTS5 full-text search for indexed emails.

Provides:
- search_fts(): Search indexed emails with BM25 ranking
- sanitize_fts_query(): Escape special FTS5 syntax characters

FTS5 query syntax supported:
- Simple terms: "meeting notes"
- Phrases: '"exact phrase"'
- Boolean: "meeting OR notes"
- Prefix: "meet*"
- Column filter: "subject:urgent"
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from typing import Any

from .mailbox_resolver import exclusion_clause, resolve_for_search

# Characters that make a bare FTS5 token dangerous
# (hyphens = NOT, colons = column filter, parens = grouping, etc.)
_HAS_SPECIAL = re.compile(r"['\-\(\)\:\^]")

# FTS5 boolean operators that should be passed through
_FTS5_OPERATORS = {"OR", "AND", "NOT"}


def _tokenize_fts_query(query: str) -> list[str]:
    """Split query into phrase blocks and bare tokens.

    Balanced double-quoted segments are kept intact (including quotes).
    Unbalanced quotes are dropped.

    Returns:
        List of tokens — quoted phrases and individual bare words.
    """
    tokens: list[str] = []
    i = 0
    n = len(query)

    while i < n:
        # Skip whitespace
        if query[i].isspace():
            i += 1
            continue

        # Check for opening double quote
        if query[i] == '"':
            # Look for closing quote
            end = query.find('"', i + 1)
            if end != -1:
                # Balanced phrase — keep as-is
                tokens.append(query[i : end + 1])
                i = end + 1
            else:
                # Unbalanced quote — skip it
                i += 1
        else:
            # Bare token — collect until whitespace or quote
            start = i
            while i < n and not query[i].isspace() and query[i] != '"':
                i += 1
            tokens.append(query[start:i])

    return tokens


def _sanitize_bare_token(token: str) -> str:
    """Sanitize a single bare FTS5 token.

    FTS5 escaping works by wrapping in double quotes — backslash
    escaping is NOT supported. Tokens containing special characters
    are wrapped in ``"..."`` to prevent operator interpretation.

    Preserves:
    - Trailing ``*`` (prefix search)
    - Boolean operators (OR, AND, NOT)
    """
    # Preserve boolean operators
    if token in _FTS5_OPERATORS:
        return token

    # Reject bare wildcards — FTS5 requires a prefix term
    if token == "*":
        return ""

    # Check for trailing wildcard
    has_wildcard = token.endswith("*") and len(token) > 1
    core = token[:-1] if has_wildcard else token

    # If the core contains special FTS5 chars, wrap in double quotes
    if _HAS_SPECIAL.search(core):
        # Escape internal double quotes by doubling them
        safe_core = '"' + core.replace('"', '""') + '"'
        # Wildcard must go outside the quotes for FTS5
        return safe_core + "*" if has_wildcard else safe_core

    return token


def _quote_dangling_operators(parts: list[str]) -> list[str]:
    """Turn boolean operators that have no operand into plain words.

    FTS5 operators are binary: a query that starts or ends with one
    (``"NOT spam"``, ``"budget OR"``), or that has two in a row, is a
    syntax error. Such an operator is quoted so it is searched as an
    ordinary word instead of failing the whole query.
    """
    out: list[str] = []
    last = len(parts) - 1
    for i, part in enumerate(parts):
        if part in _FTS5_OPERATORS and (
            i == 0 or i == last or parts[i - 1] in _FTS5_OPERATORS
        ):
            out.append(f'"{part}"')
        else:
            out.append(part)
    return out


def _escape_all_special(query: str) -> str:
    """Aggressively quote ALL special tokens as last-resort fallback.

    Used when the first search attempt raises a syntax error.
    Each term is individually quoted to preserve multi-term semantics
    (unlike wrapping in one big phrase, which changes OR → phrase).
    """
    words = query.split()
    escaped: list[str] = []
    for word in words:
        if word in _FTS5_OPERATORS:
            escaped.append(word)
        else:
            # Wrap in double quotes (FTS5's escaping mechanism)
            safe = '"' + word.replace('"', '""') + '"'
            escaped.append(safe)
    return " ".join(escaped)


def add_account_mailbox_filter(
    sql: str,
    params: list,
    account: str | None,
    mailbox: str | None,
    table_alias: str = "e",
    exclude_mailboxes: list[str] | None = None,
    exclude_accounts: list[str] | None = None,
    *,
    before: str | None = None,
    after: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> str:
    """
    Add account/mailbox/date WHERE clauses to a SQL query.

    This helper reduces repetition when building filtered queries.
    Modifies params in-place and returns the updated SQL string.

    Mailbox values are resolved against the stored full paths first
    (see :mod:`.mailbox_resolver`), so ``"Nebenkosten"`` finds
    ``Ablage/Nebenkosten`` and ``"[Gmail]"`` its whole subtree.

    Args:
        sql: Base SQL query string
        params: List of query parameters (modified in-place)
        account: Optional account filter
        mailbox: Optional mailbox filter
        table_alias: Table alias prefix (default: "e")
        exclude_mailboxes: Optional list of mailboxes to exclude
        exclude_accounts: Optional list of account UUIDs to exclude.
            Matched case-sensitively (the `account` column stores
            UUIDs; callers resolve display names -> UUIDs upstream).
        before: Exclude emails on/after this date (YYYY-MM-DD)
        after: Include emails on/after this date (YYYY-MM-DD)
        conn: Index connection; required with ``mailbox`` or
            ``exclude_mailboxes``, which resolve against it

    Returns:
        Updated SQL string with added WHERE clauses

    Raises:
        AmbiguousMailboxError: ``mailbox`` is a leaf of several paths.
    """
    if mailbox or exclude_mailboxes:
        if conn is None:
            raise TypeError("mailbox filters need conn to resolve against")
        resolve_conn = conn
    if account:
        sql += f" AND {table_alias}.account = ?"
        params.append(account)
    if mailbox:
        paths = resolve_for_search(
            resolve_conn,
            mailbox,
            account=account,
            exclude_accounts=exclude_accounts,
        )
        # No match leaves an empty "IN ()", which SQLite evaluates to
        # false: an unknown mailbox still matches nothing.
        placeholders = ", ".join("?" for _ in paths)
        sql += f" AND {table_alias}.mailbox IN ({placeholders})"
        params.extend(paths)
    if exclude_mailboxes:
        clause, clause_params = exclusion_clause(
            resolve_conn, f"{table_alias}.mailbox", exclude_mailboxes
        )
        sql += f" AND {clause}"
        params.extend(clause_params)
    if exclude_accounts:
        placeholders = ", ".join("?" for _ in exclude_accounts)
        sql += f" AND {table_alias}.account NOT IN ({placeholders})"
        params.extend(exclude_accounts)
    if after:
        sql += f" AND {table_alias}.date_received >= ?"
        params.append(after)
    if before:
        sql += f" AND {table_alias}.date_received < ?"
        params.append(before)
    return sql


@dataclass
class SearchResult:
    """A single search result with ranking info."""

    id: int
    account: str
    mailbox: str
    subject: str
    sender: str
    content_snippet: str
    date_received: str
    score: float


def sanitize_fts_query(query: str) -> str:
    """Sanitize a query string for safe FTS5 use.

    Preserves:
    - Balanced double-quoted phrases: ``"exact phrase"``
    - Trailing ``*`` for prefix search: ``meet*``
    - Boolean operators: ``OR``, ``AND``, ``NOT``

    Escapes:
    - Unbalanced quotes, colons, carets, parentheses, single quotes

    Args:
        query: Raw user query

    Returns:
        Sanitized query safe for FTS5
    """
    if not query or not query.strip():
        return ""

    query = query.strip()
    tokens = _tokenize_fts_query(query)

    sanitized_parts: list[str] = []
    for token in tokens:
        if token.startswith('"') and token.endswith('"'):
            # Already a balanced phrase — pass through
            sanitized_parts.append(token)
        else:
            cleaned = _sanitize_bare_token(token)
            if cleaned:
                sanitized_parts.append(cleaned)

    return " ".join(_quote_dangling_operators(sanitized_parts))


def _extract_snippet(content: str, max_length: int = 150) -> str:
    """Extract a snippet from content for display."""
    if not content:
        return ""

    # Remove excessive whitespace
    text = " ".join(content.split())

    if len(text) <= max_length:
        return text

    # Truncate and add ellipsis
    return text[:max_length].rsplit(" ", 1)[0] + "..."


def search_fts(
    conn: sqlite3.Connection,
    query: str,
    account: str | None = None,
    mailbox: str | None = None,
    limit: int = 20,
    *,
    column: str | None = None,
    exclude_mailboxes: list[str] | None = None,
    exclude_accounts: list[str] | None = None,
    before: str | None = None,
    after: str | None = None,
    offset: int = 0,
    _is_retry: bool = False,
) -> list[SearchResult]:
    """
    Search indexed emails using FTS5 with BM25 ranking.

    Args:
        conn: Database connection
        query: Search query (supports FTS5 syntax)
        account: Optional account filter
        mailbox: Optional mailbox filter
        limit: Maximum results (default: 20)
        column: Optional FTS5 column filter ("subject", "sender",
            or "content"). Prepended as ``column:query`` after
            sanitization so the prefix isn't escaped.
        before: Exclude emails on/after this date (YYYY-MM-DD)
        after: Include emails on/after this date (YYYY-MM-DD)

    Returns:
        List of SearchResult ordered by relevance (BM25 score)
    """
    if not query or not query.strip():
        return []

    # Sanitize query for FTS5 (skip on retry to avoid double-escaping)
    safe_query = query if _is_retry else sanitize_fts_query(query)

    # Apply column filter AFTER sanitization so the colon isn't escaped.
    # Wrap in parens so ALL terms are scoped to the column —
    # without parens, "subject:meeting notes" only applies subject:
    # to the first term; "notes" would match any column.
    if column and column in ("subject", "sender", "content"):
        safe_query = f"{column}:({safe_query})"

    if not safe_query:
        return []

    # Build the SQL query with optional filters
    # BM25 returns negative scores (more negative = better match)
    # We negate it for intuitive positive scores
    # Note: FTS5 content_rowid='rowid' links to emails.rowid
    sql = """
        SELECT
            e.message_id,
            e.account,
            e.mailbox,
            e.subject,
            e.sender,
            e.content,
            e.date_received,
            -bm25(emails_fts, 1.0, 0.5, 2.0) as score
        FROM emails_fts
        JOIN emails e ON emails_fts.rowid = e.rowid
        WHERE emails_fts MATCH ?
    """

    params: list = [safe_query]
    sql = add_account_mailbox_filter(
        sql,
        params,
        account,
        mailbox,
        exclude_mailboxes=exclude_mailboxes,
        exclude_accounts=exclude_accounts,
        before=before,
        after=after,
        conn=conn,
    )
    sql += " ORDER BY score DESC LIMIT ?"
    params.append(limit)
    if offset:
        sql += " OFFSET ?"
        params.append(offset)

    try:
        cursor = conn.execute(sql, params)
        results = []

        for row in cursor:
            results.append(
                SearchResult(
                    id=row["message_id"],
                    account=row["account"],
                    mailbox=row["mailbox"],
                    subject=row["subject"] or "",
                    sender=row["sender"] or "",
                    content_snippet=_extract_snippet(row["content"]),
                    date_received=row["date_received"] or "",
                    score=round(row["score"], 3),
                )
            )

        return results

    except sqlite3.OperationalError as e:
        # FTS5 syntax error — retry with aggressive per-term escaping
        # (preserves multi-term semantics unlike wrapping in quotes)
        if "fts5: syntax error" in str(e).lower() and not _is_retry:
            escaped_query = _escape_all_special(query)
            return search_fts(
                conn,
                escaped_query,
                account=account,
                mailbox=mailbox,
                limit=limit,
                column=column,
                exclude_mailboxes=exclude_mailboxes,
                exclude_accounts=exclude_accounts,
                before=before,
                after=after,
                offset=offset,
                _is_retry=True,
            )
        raise


def search_fts_highlight(
    conn: sqlite3.Connection,
    query: str,
    account: str | None = None,
    mailbox: str | None = None,
    limit: int = 20,
    *,
    column: str | None = None,
    exclude_mailboxes: list[str] | None = None,
    exclude_accounts: list[str] | None = None,
    before: str | None = None,
    after: str | None = None,
    offset: int = 0,
    _is_retry: bool = False,
) -> list[SearchResult]:
    """
    Search with highlighted snippets showing match context.

    Uses FTS5 ``highlight()`` and ``snippet()`` to wrap matched
    terms in ``**`` markers.  Falls back to :func:`search_fts`
    on any FTS5 error.

    Args:
        conn: Database connection
        query: Search query
        account: Optional account filter
        mailbox: Optional mailbox filter
        limit: Maximum results
        column: Optional FTS5 column filter
        exclude_mailboxes: Mailboxes to exclude
        before: Exclude emails on/after this date (YYYY-MM-DD)
        after: Include emails on/after this date (YYYY-MM-DD)

    Returns:
        List of SearchResult with highlighted content_snippet
    """
    if not query or not query.strip():
        return []

    safe_query = query if _is_retry else sanitize_fts_query(query)

    if column and column in ("subject", "sender", "content"):
        safe_query = f"{column}:({safe_query})"

    if not safe_query:
        return []

    # Two-phase query. FTS5 auxiliary functions (highlight/snippet)
    # re-tokenize the full column text for every candidate row, and
    # SQLite evaluates them BEFORE the ORDER BY/LIMIT sorter prunes.
    # A single-query form therefore ran snippet() over every match —
    # ~1.5-4s for a common term on a ~130K-row index. Rank + filter
    # in a rowid-only subquery first, then highlight only the page
    # that survives (~0.3s). Same rows, same order, same scores.
    #
    # The unary ``+`` on the outer rowid is load-bearing: without it
    # SQLite hands the IN list to FTS5 as a rowid-equality constraint
    # and re-runs the MATCH once per result row (~10ms each for a
    # phrase). With it, the outer is a single MATCH pass and the IN
    # is a cheap post-filter applied before the aux functions run.
    inner = """
        SELECT emails_fts.rowid
        FROM emails_fts
        JOIN emails e ON emails_fts.rowid = e.rowid
        WHERE emails_fts MATCH ?
    """
    inner_params: list = [safe_query]
    inner = add_account_mailbox_filter(
        inner,
        inner_params,
        account,
        mailbox,
        exclude_mailboxes=exclude_mailboxes,
        exclude_accounts=exclude_accounts,
        before=before,
        after=after,
        conn=conn,
    )
    inner += " ORDER BY bm25(emails_fts, 1.0, 0.5, 2.0) LIMIT ?"
    inner_params.append(limit)
    if offset:
        inner += " OFFSET ?"
        inner_params.append(offset)

    sql = f"""
        SELECT
            e.message_id,
            e.account,
            e.mailbox,
            highlight(emails_fts, 0, '**', '**') as subject_hl,
            e.sender,
            snippet(emails_fts, 2, '**', '**', '...', 32)
                as content_snippet,
            e.date_received,
            -bm25(emails_fts, 1.0, 0.5, 2.0) as score
        FROM emails_fts
        JOIN emails e ON emails_fts.rowid = e.rowid
        WHERE emails_fts MATCH ?
          AND +emails_fts.rowid IN ({inner})
        ORDER BY score DESC
    """
    params: list = [safe_query, *inner_params]

    try:
        cursor = conn.execute(sql, params)
        results = []

        for row in cursor:
            results.append(
                SearchResult(
                    id=row["message_id"],
                    account=row["account"],
                    mailbox=row["mailbox"],
                    subject=row["subject_hl"] or "",
                    sender=row["sender"] or "",
                    content_snippet=row["content_snippet"] or "",
                    date_received=row["date_received"] or "",
                    score=round(row["score"], 3),
                )
            )

        return results

    except sqlite3.OperationalError as e:
        if "fts5: syntax error" in str(e).lower() and not _is_retry:
            escaped = _escape_all_special(query)
            return search_fts_highlight(
                conn,
                escaped,
                account=account,
                mailbox=mailbox,
                limit=limit,
                column=column,
                exclude_mailboxes=exclude_mailboxes,
                exclude_accounts=exclude_accounts,
                before=before,
                after=after,
                offset=offset,
                _is_retry=True,
            )
        # Fall back to basic search on other errors
        return search_fts(
            conn,
            query,
            account,
            mailbox,
            limit,
            column=column,
            exclude_mailboxes=exclude_mailboxes,
            exclude_accounts=exclude_accounts,
            before=before,
            after=after,
            offset=offset,
        )


def count_matches(
    conn: sqlite3.Connection,
    query: str,
    account: str | None = None,
    mailbox: str | None = None,
    exclude_accounts: list[str] | None = None,
) -> int:
    """
    Count total matches for a query without returning results.

    Useful for pagination or showing "X results found".

    Args:
        conn: Database connection
        query: Search query
        account: Optional account filter
        mailbox: Optional mailbox filter
        exclude_accounts: Account UUIDs left out of the count and of
            mailbox resolution, as in :func:`search_fts`

    Returns:
        Total number of matching emails
    """
    if not query or not query.strip():
        return 0

    safe_query = sanitize_fts_query(query)
    if not safe_query:
        return 0

    sql = """
        SELECT COUNT(*)
        FROM emails_fts
        JOIN emails e ON emails_fts.rowid = e.rowid
        WHERE emails_fts MATCH ?
    """

    params: list = [safe_query]
    sql = add_account_mailbox_filter(
        sql,
        params,
        account,
        mailbox,
        exclude_accounts=exclude_accounts,
        conn=conn,
    )

    try:
        cursor = conn.execute(sql, params)
        return cursor.fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def search_attachments(
    conn: sqlite3.Connection,
    query: str,
    account: str | None = None,
    mailbox: str | None = None,
    limit: int = 20,
    exclude_mailboxes: list[str] | None = None,
    exclude_accounts: list[str] | None = None,
    *,
    before: str | None = None,
    after: str | None = None,
    offset: int = 0,
) -> list[dict]:
    """Search attachments by filename using SQL LIKE.

    Moved from server.py to keep SQL out of the MCP layer.

    Args:
        conn: Database connection
        query: Filename search terms. Each whitespace-separated term
            must appear somewhere in the filename, in any order.
        account: Optional account filter
        mailbox: Optional mailbox filter
        limit: Maximum results
        exclude_mailboxes: Mailboxes to exclude
        before: Exclude emails on/after this date (YYYY-MM-DD)
        after: Include emails on/after this date (YYYY-MM-DD)

    Returns:
        List of dicts with message_id, account, mailbox,
        subject, sender, date_received, filename
    """
    terms = query.split() or [query]
    sql = """
        SELECT e.message_id, e.account, e.mailbox,
               e.subject, e.sender, e.date_received,
               a.filename
        FROM attachments a
        JOIN emails e ON a.email_rowid = e.rowid
        WHERE 1=1
    """
    sql += " AND a.filename LIKE ?" * len(terms)
    params: list = [f"%{term}%" for term in terms]
    sql = add_account_mailbox_filter(
        sql,
        params,
        account,
        mailbox,
        exclude_mailboxes=exclude_mailboxes,
        exclude_accounts=exclude_accounts,
        before=before,
        after=after,
        conn=conn,
    )
    sql += " ORDER BY e.date_received DESC LIMIT ?"
    params.append(limit)
    if offset:
        sql += " OFFSET ?"
        params.append(offset)

    cursor = conn.execute(sql, params)
    return [
        {
            "message_id": row["message_id"],
            "account": row["account"],
            "mailbox": row["mailbox"],
            "subject": row["subject"],
            "sender": row["sender"],
            "date_received": row["date_received"],
            "filename": row["filename"],
        }
        for row in cursor
    ]


def _fold_accents(text: str) -> str:
    """Lowercase and strip diacritics ("Réunion" -> "reunion")."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def detect_matched_columns(query: str, result: Any) -> str:
    """Detect which columns the query matched in.

    Extracts search terms from the query and checks them against
    the result's subject, sender, and content_snippet using simple
    Python string matching.

    Moved from server.py to keep presentation logic in the search layer.

    Args:
        query: The search query string
        result: Object with subject, sender attributes

    Returns:
        Comma-separated list like ``"subject, body"``
    """
    # Whole words, accents folded, as the unicode61 tokenizer does:
    # "réunion" is one term, not "r" + "union".
    terms = re.findall(r"[^\W_]+", _fold_accents(query))
    if not terms:
        return "body"

    matched = []

    subject_lower = _fold_accents(result.subject or "")
    sender_lower = _fold_accents(result.sender or "")

    if any(t in subject_lower for t in terms):
        matched.append("subject")
    if any(t in sender_lower for t in terms):
        matched.append("sender")

    # Body is always included since FTS5 matched the whole content
    matched.append("body")

    return ", ".join(matched)
