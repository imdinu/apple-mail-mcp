"""Direct disk reading of Apple Mail .emlx files.

This module reads emails directly from ~/Library/Mail/V10/ for fast indexing.
Requires Full Disk Access permission for the terminal.

Mail.app storage structure:
    ~/Library/Mail/V10/
    ├── [Account-UUID]/
    │   └── [Mailbox].mbox/
    │       └── Data/x/y/Messages/
    │           ├── 12345.emlx
    │           └── 12346.emlx
    └── MailData/
        └── Envelope Index    # Apple's metadata DB, read by envelope_direct.py

.emlx file format:
    1255                      ← Byte count of MIME content
    From: sender@example.com  ← RFC 5322 headers + body
    Subject: Hello
    ...
    <?xml version="1.0"?>     ← Plist metadata footer
    <plist>...</plist>
"""

from __future__ import annotations

import base64
import binascii
import email
import logging
import mimetypes
import os
import plistlib
import quopri
import re
import unicodedata
import warnings
from dataclasses import dataclass, field
from email.errors import HeaderParseError
from email.header import Header, decode_header, make_header
from email.utils import getaddresses
from pathlib import Path
from typing import TYPE_CHECKING

from .mailbox_resolver import excludes_mailbox, normalize_mailbox

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# Mail.app version folder (V10 for macOS Catalina+)
# Deprecated: use find_mail_directory() which auto-detects.
MAIL_VERSION = "V10"

# Cached result of find_mail_directory()
_cached_mail_dir: Path | None = None

# Charsets that mean "raw bytes, no declared encoding".
_UNKNOWN_CHARSETS = ("unknown-8bit", "unknown", "")

# A header folded over several lines: a line break followed by the
# whitespace that marks the continuation. It reads as one space.
_FOLD = re.compile(r"\r?\n[ \t]+")

# RFC 2047 encoded word: =?charset?encoding?text?=
_ENCODED_WORD = re.compile(r"=\?([^?\s]+)\?([bBqQ])\?([^?]*)\?=")


def _decode_bytes(value: bytes, charset: str = "") -> str:
    """Decode raw header bytes without losing non-ASCII characters.

    ``unknown-8bit`` means "raw bytes, no declared encoding". Rendering
    those bytes as ASCII replaces every non-ASCII byte with U+FFFD - one
    replacement character per byte, so a single 4-byte emoji turns into
    four. Those byte runs are UTF-8 in practice, so they are decoded as
    UTF-8 here; ``errors="replace"`` is only the last resort for bytes
    that are not valid UTF-8.
    """
    name = (charset or "").lower()
    if name in _UNKNOWN_CHARSETS:
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.decode("utf-8", errors="replace")
    try:
        return value.decode(charset)
    except (UnicodeDecodeError, LookupError):
        pass
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("utf-8", errors="replace")


def _decode_header_parts(parts: list[tuple[object, object]]) -> list[str]:
    """Turn ``decode_header()`` parts into text pieces."""
    out: list[str] = []
    for value, charset in parts:
        if isinstance(value, bytes):
            name = charset if isinstance(charset, str) else ""
            out.append(_decode_bytes(value, name))
        else:
            out.append(value if isinstance(value, str) else str(value))
    return out


def _decode_encoded_words(text: str) -> str:
    """Decode RFC 2047 encoded words inside already-decoded text.

    For headers that carry raw 8-bit bytes next to an encoded word:
    :func:`email.header.decode_header` escapes the non-ASCII part of
    such a string, so the words are split out here and everything else
    is kept verbatim. Whitespace between two adjacent encoded words is
    dropped (RFC 2047 section 6.2), and adjacent words in the same
    charset are joined before decoding so a character split across two
    words survives.
    """
    if "=?" not in text:
        return text
    out: list[str] = []
    pending = bytearray()
    pending_charset = ""
    prev_encoded = False
    last = 0

    def flush() -> None:
        if pending:
            out.append(_decode_bytes(bytes(pending), pending_charset))
            pending.clear()

    for match in _ENCODED_WORD.finditer(text):
        gap = text[last : match.start()]
        last = match.end()
        charset = match.group(1).lower()
        payload = match.group(3)
        try:
            if match.group(2).lower() == "b":
                # Tolerate missing padding, reject anything else.
                padded = payload + "=" * (-len(payload) % 4)
                data = base64.b64decode(padded, validate=True)
            else:
                data = quopri.decodestring(payload.replace("_", " "))
        except (ValueError, binascii.Error):
            flush()
            out.append(gap)
            out.append(match.group(0))
            prev_encoded = False
            continue
        joins_previous = prev_encoded and not gap.strip()
        if not (joins_previous and charset == pending_charset):
            flush()
            if not joins_previous:
                out.append(gap)
            pending_charset = charset
        pending += data
        prev_encoded = True
    flush()
    out.append(text[last:])
    return "".join(out)


def _header_text(value: object) -> str:
    """Return a header value as text, or "" when the header is absent.

    A header with raw 8-bit bytes arrives as an
    :class:`email.header.Header` under the compat32 policy; its bytes
    are decoded as UTF-8 rather than through ``str()``, which renders
    each non-ASCII byte as U+FFFD. Encoded words are left as they are.
    """
    if value is None:
        return ""
    if isinstance(value, Header):
        return "".join(_decode_header_parts(decode_header(value)))
    return str(value)


def _decode_header_text(raw: object) -> str:
    """Decode a mail header into display text.

    A header folded over several lines is joined into one. Pure-ASCII
    text goes through the stdlib RFC 2047 decoder. Text that
    carries non-ASCII characters outside an encoded word (raw 8-bit
    bytes in the header) is decoded as UTF-8 and scanned for encoded
    words afterwards, because the stdlib decoder escapes that text.
    """
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = _header_text(raw)
    text = _FOLD.sub(" ", text)
    if text.isascii():
        return str(make_header(decode_header(text)))
    return _decode_encoded_words(text)


def _detect_mail_version() -> str:
    """Auto-detect the highest Mail.app version directory.

    Scans ``~/Library/Mail/`` for directories matching ``V<number>``
    and returns the highest version (e.g. ``"V11"`` if V10 and V11
    both exist).  Falls back to ``"V10"`` if none are found.

    Returns:
        Version string like ``"V10"`` or ``"V11"``.
    """
    mail_base = Path.home() / "Library" / "Mail"
    if not mail_base.is_dir():
        return MAIL_VERSION

    versions: list[tuple[int, str]] = []
    try:
        for entry in mail_base.iterdir():
            if (
                entry.is_dir()
                and entry.name.startswith("V")
                and entry.name[1:].isdigit()
            ):
                versions.append((int(entry.name[1:]), entry.name))
    except PermissionError:
        return MAIL_VERSION

    if not versions:
        return MAIL_VERSION

    # Return highest version
    versions.sort()
    return versions[-1][1]


def extract_message_id(path: Path) -> int:
    """Extract the numeric message ID from an .emlx filename.

    Handles both regular (``12345.emlx``) and partial
    (``12345.partial.emlx``) filenames by splitting on the first dot.

    Args:
        path: Path to an .emlx file

    Returns:
        Integer message ID

    Raises:
        ValueError: If the filename does not start with a number
    """
    return int(path.name.split(".")[0])


# Maximum email file size to prevent OOM from malformed/huge files (25 MB)
MAX_EMLX_SIZE = 25 * 1024 * 1024


@dataclass
class AttachmentInfo:
    """Metadata for a single email attachment."""

    filename: str
    mime_type: str
    file_size: int
    content_id: str | None


@dataclass
class EmlxEmail:
    """Parsed email from .emlx file."""

    id: int
    subject: str
    sender: str
    content: str
    date_received: str
    emlx_path: Path
    attachments: list[AttachmentInfo] | None = None
    # Extended fields (populated by parse_emlx when available)
    read: bool | None = None
    flagged: bool | None = None
    date_sent: str = ""
    reply_to: str = ""
    message_id_header: str = ""
    to: list[dict[str, str]] = field(default_factory=list)
    cc: list[dict[str, str]] = field(default_factory=list)


def _read_recipients(
    msg: email.message.Message, header: str
) -> list[dict[str, str]]:
    """Parse an address header into ``[{name, address}]``.

    Addresses are split before RFC 2047 decoding so an encoded comma
    stays inside its display name. Repeated headers are merged; a name
    that fails to decode is kept raw rather than dropping the message.
    """
    recipients = []
    values = [_header_text(v) for v in msg.get_all(header, [])]
    for name, address in getaddresses(values):
        if not address:
            continue
        try:
            name = _decode_header_text(name)
        except (UnicodeDecodeError, LookupError, HeaderParseError):
            pass
        recipients.append({"name": name, "address": address})
    return recipients


class EmlxParseError(Exception):
    """parse_emlx could not turn ``path`` into an :class:`EmlxEmail`.

    Raised for any exception the parser does not handle itself — a read
    error, a header that breaks the stdlib, a bug — with the original
    exception as ``cause`` (and ``__cause__``). Callers that index many
    files catch this per file and record it in the dead-letter queue
    instead of aborting the whole pass (#125). Two documented outcomes
    stay silent: a file that is not .emlx-shaped (too large, no
    byte-count line) or no longer exists returns ``None``, and the
    plist footer is parsed best-effort (a broken plist only loses
    read/flagged/date fallback).
    """

    def __init__(self, path: Path, cause: BaseException) -> None:
        super().__init__(f"{path}: {cause}")
        self.path = path
        self.cause = cause
        # ``raise … from`` sets this too; set it here so an instance
        # built directly (tests, other callers) carries its cause.
        self.__cause__ = cause


def find_mail_directory() -> Path:
    """
    Find the Apple Mail data directory.

    Auto-detects the highest ``V*`` version directory under
    ``~/Library/Mail/``.  The result is cached for the lifetime
    of the process.

    Returns:
        Path to the Mail data directory (e.g. ``~/Library/Mail/V10/``)

    Raises:
        FileNotFoundError: If directory doesn't exist
        PermissionError: If Full Disk Access is not granted
    """
    global _cached_mail_dir
    if _cached_mail_dir is not None:
        return _cached_mail_dir

    version = _detect_mail_version()
    mail_dir = Path.home() / "Library" / "Mail" / version

    if not mail_dir.exists():
        raise FileNotFoundError(
            f"Mail directory not found: {mail_dir}\n"
            "Ensure Apple Mail has been used on this Mac."
        )

    # Test access by trying to list contents
    try:
        next(mail_dir.iterdir(), None)
    except PermissionError as e:
        raise PermissionError(
            f"Cannot access {mail_dir}\n"
            "Grant Full Disk Access to the app that runs this "
            "process — the terminal for a command you typed, the MCP "
            "client for a server it started:\n"
            "  System Settings → Privacy & Security → "
            "Full Disk Access"
        ) from e

    _cached_mail_dir = mail_dir
    return mail_dir


class EmlxSkipped(Exception):
    """Why :func:`parse_emlx` passed over a file. Never raised: it
    carries the reason into the record of files that are not indexed.
    """


def skip_reason(path: Path) -> str | None:
    """Why :func:`parse_emlx` returns None for ``path``, in words a
    user can act on; None if the file gives no such reason (or cannot
    be read to find out).
    """
    megabyte = 1024 * 1024
    try:
        size = path.stat().st_size
        if size > MAX_EMLX_SIZE:
            return (
                f"larger than {MAX_EMLX_SIZE // megabyte} MB "
                f"({size / megabyte:.0f} MB)"
            )
        with path.open("rb") as f:
            head = f.read(64)
    except OSError:
        return None
    first_line, newline, _ = head.partition(b"\n")
    try:
        if not newline:
            raise ValueError
        int(first_line.strip())
    except ValueError:
        return "not a message file: no byte count on the first line"
    return None


def parse_emlx(path: Path) -> EmlxEmail | None:
    """
    Parse a single .emlx file.

    .emlx format:
    1. First line: byte count of MIME content
    2. MIME message (RFC 5322)
    3. XML plist footer with Apple metadata

    Args:
        path: Path to .emlx file

    Returns:
        EmlxEmail with parsed content, or None if the file is not
        .emlx-shaped (over MAX_EMLX_SIZE, or no byte-count line) or
        no longer exists.

    Raises:
        EmlxParseError: for anything else that goes wrong — the file
            could not be read, a header broke the stdlib parsers, the
            MIME parse itself failed. The original exception is
            ``cause`` so callers can still retry a read error.
    """
    try:
        # Check file size to prevent OOM from huge/malformed files
        if path.stat().st_size > MAX_EMLX_SIZE:
            return None

        content = path.read_bytes()

        # Find the byte count on first line
        newline_idx = content.find(b"\n")
        if newline_idx == -1:
            return None

        try:
            byte_count = int(content[:newline_idx].strip())
        except ValueError:
            return None

        # Extract MIME content
        mime_start = newline_idx + 1
        mime_end = mime_start + byte_count
        mime_content = content[mime_start:mime_end]

        # Parse MIME message
        msg = email.message_from_bytes(mime_content)

        # Extract subject with proper decoding. A broken RFC 2047
        # encoded-word (bad base64) raises HeaderParseError, which is
        # not a ValueError — fall back to the raw text like the
        # UnicodeDecodeError branch does (#125).
        subject = _header_text(msg["Subject"])
        if subject:
            try:
                subject = _decode_header_text(msg["Subject"])
            except (UnicodeDecodeError, LookupError, HeaderParseError):
                pass

        # Extract sender
        sender = _header_text(msg["From"])
        if sender:
            try:
                sender = _decode_header_text(msg["From"])
            except (UnicodeDecodeError, LookupError, HeaderParseError):
                pass

        # Extract received date from Received header (delivery time)
        # Falls back to Date header if no Received header exists
        date_received = ""
        received_header = _header_text(msg["Received"])
        if received_header:
            try:
                from email.utils import parsedate_to_datetime

                # RFC 5322: Received header ends with "; <date>"
                semicolon_idx = received_header.rfind(";")
                if semicolon_idx != -1:
                    date_part = received_header[semicolon_idx + 1 :].strip()
                    dt = parsedate_to_datetime(date_part)
                    date_received = dt.isoformat()
            except (ValueError, TypeError):
                pass
        # A Date header the stdlib cannot parse (a raw non-ASCII byte
        # where the timezone sign belongs, in pre-2010 mail migrated
        # from other MTAs) is kept as text, but only as the last resort
        # behind the plist's date-received below.
        date_header = _header_text(msg["Date"])
        unparsed_date = ""
        if not date_received and date_header:
            try:
                from email.utils import parsedate_to_datetime

                dt = parsedate_to_datetime(date_header)
                date_received = dt.isoformat()
            except (ValueError, TypeError):
                unparsed_date = date_header

        # Extract body text
        body = _extract_body_text(msg)

        # Extract attachment metadata
        attachments = _extract_attachments(msg, emlx_path=path)

        # Extract message ID from filename (handles .partial.emlx)
        msg_id = extract_message_id(path)

        # Extract sent date from Date header (composition time)
        date_sent = ""
        if date_header:
            try:
                from email.utils import parsedate_to_datetime

                dt = parsedate_to_datetime(date_header)
                date_sent = dt.isoformat()
            except (ValueError, TypeError):
                date_sent = date_header

        reply_to = _header_text(msg["Reply-To"])
        if reply_to:
            try:
                reply_to = _decode_header_text(msg["Reply-To"])
            except (UnicodeDecodeError, LookupError, HeaderParseError):
                pass

        message_id_header = _header_text(msg.get("Message-ID", ""))

        # Extract read/flagged from plist footer flags bitmask
        read = None
        flagged = None
        plist_data = content[mime_end:]
        if plist_data.strip():
            try:
                plist = plistlib.loads(plist_data)
                flags = plist.get("flags", 0)
                read = bool(flags & (1 << 0))
                flagged = bool(flags & (1 << 4))
                if not date_received:
                    ts = plist.get("date-received")
                    if ts:
                        from datetime import UTC, datetime

                        dt = datetime.fromtimestamp(ts, tz=UTC)
                        date_received = dt.isoformat()
            except Exception:
                pass  # Plist parsing is best-effort
        if not date_received:
            date_received = unparsed_date

        return EmlxEmail(
            id=msg_id,
            subject=subject,
            sender=sender,
            content=body,
            date_received=date_received,
            emlx_path=path,
            attachments=attachments or None,
            read=read,
            flagged=flagged,
            date_sent=date_sent,
            reply_to=reply_to,
            message_id_header=message_id_header,
            to=_read_recipients(msg, "To"),
            cc=_read_recipients(msg, "Cc"),
        )

    except FileNotFoundError:
        # Gone between inventory and parse (Mail.app moved or deleted
        # it): not a parse failure, the next sync drops it. Keep None.
        return None
    except Exception as e:
        # Never swallow anything else: the caller decides whether to
        # retry (a read error while Mail.app is still writing), record
        # the file in the dead-letter queue, or skip it. Returning None
        # here used to hide read errors from the DLQ entirely (#125).
        raise EmlxParseError(path, e) from e


def _decoded_payload(part: email.message.Message) -> bytes | None:
    """``part.get_payload(decode=True)`` narrowed to bytes.

    The stdlib signature is ``Message | bytes | Any``; for a leaf part
    it is always ``bytes`` (or ``None``), but narrowing here keeps every
    caller type-clean without per-site asserts.
    """
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) and payload else None


def _extract_body_text(msg: email.message.Message) -> str:
    """
    Extract plain text body from email message.

    Handles multipart messages, preferring text/plain over text/html.
    A text part sent as an attachment is a file, not part of the body.
    """
    if msg.is_multipart():
        text_parts = []
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/plain" and not _is_attachment(part):
                payload = _decoded_payload(part)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        decoded = payload.decode(charset, errors="replace")
                        text_parts.append(decoded)
                    except (UnicodeDecodeError, LookupError):
                        decoded = payload.decode("utf-8", errors="replace")
                        text_parts.append(decoded)
        if text_parts:
            return "\n".join(text_parts)

        # Fallback to HTML if no plain text
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/html" and not _is_attachment(part):
                payload = _decoded_payload(part)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        html = payload.decode(charset, errors="replace")
                        return _strip_html(html)
                    except (UnicodeDecodeError, LookupError):
                        pass
        return ""
    else:
        payload = _decoded_payload(msg)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
                if msg.get_content_type() == "text/html":
                    return _strip_html(text)
                return text
            except (UnicodeDecodeError, LookupError):
                return payload.decode("utf-8", errors="replace")
        return ""


# Elements that start and end on their own line. Text inside any
# other element runs on with the text around it.
_BLOCK_TAGS = (
    "address", "article", "aside", "blockquote", "br", "caption", "dd",
    "details", "div", "dl", "dt", "fieldset", "figcaption", "figure",
    "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
    "li", "main", "nav", "noscript", "ol", "option", "p", "pre", "section",
    "summary", "table", "tbody", "td", "textarea", "tfoot", "th", "thead",
    "tr", "ul",
)  # fmt: skip

# Stands for a line break while the text is being assembled, so that
# breaks between blocks can be told apart from the line breaks in the
# HTML source, which are ordinary whitespace.
_BREAK = "\ue000"

_HTML_SPACE = re.compile(r"[ \t\n\r\f\v]+")
_HTML_BREAKS = re.compile(rf" ?{_BREAK}[ {_BREAK}]*")


def _strip_html(html: str) -> str:
    """
    HTML to text conversion.

    The text of the document body, without ``script`` and ``style``.
    Each block element (paragraph, list item, table cell, ``br`` and
    the like) is a line of its own; inline elements such as ``b`` or
    ``a`` run on with the text around them. Runs of whitespace become
    one space, as a browser shows them, except that line breaks inside
    ``pre`` are kept.

    Uses selectolax (lexbor C parser), falling back to BeautifulSoup
    if selectolax raises — this path also covers environments where the
    selectolax C extension didn't install. A real HTML parser (vs.
    regex) is required to prevent XSS-style bypass via malformed HTML
    like `<<script>` or unbalanced nesting.
    """
    text: str | None = None

    # Fast path: selectolax
    try:
        from selectolax.parser import HTMLParser

        tree = HTMLParser(html)
        for tag in tree.css("script, style"):
            tag.decompose()
        body = tree.body
        if body is None:
            text = ""
        else:
            for pre in body.css("pre"):
                for node in list(pre.traverse(include_text=True)):
                    inner = node.text_content or ""
                    if node.tag == "-text" and "\n" in inner:
                        node.replace_with(inner.replace("\n", _BREAK))
            for node in body.css(", ".join(_BLOCK_TAGS)):
                if node.tag == "br":
                    node.replace_with(_BREAK)
                else:
                    node.insert_before(_BREAK)
                    node.insert_after(_BREAK)
            text = body.text(separator="", strip=False)
    except Exception:
        text = None

    # Fallback: BeautifulSoup
    if text is None:
        try:
            from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore", category=XMLParsedAsHTMLWarning
                )
                soup = BeautifulSoup(html, "html.parser")
            for element in soup(["script", "style"]):
                element.decompose()
            for pre in soup("pre"):
                for string in pre.find_all(string=True):
                    if "\n" in string:
                        string.replace_with(string.replace("\n", _BREAK))
            for element in soup(list(_BLOCK_TAGS)):
                if element.name == "br":
                    element.replace_with(_BREAK)
                else:
                    element.insert_before(_BREAK)
                    element.insert_after(_BREAK)
            text = soup.get_text()
        except Exception:
            # Both parsers failed — return empty string so a single bad
            # email doesn't crash the scan.
            return ""

    text = _HTML_SPACE.sub(" ", text)
    text = _HTML_BREAKS.sub("\n", text)
    return text.strip()


def _part_filename(part: email.message.Message) -> str:
    """The file name a MIME part declares, or "" when it has none.

    A name written as an RFC 2047 encoded word
    (``filename="=?UTF-8?B?...?="``) is decoded. That form is not
    standard for a parameter, but mail clients send it.
    """
    name = part.get_filename() or ""
    if "=?" in name:
        try:
            return _decode_header_text(name)
        except (UnicodeDecodeError, LookupError, HeaderParseError):
            pass
    return name


def _is_attachment(part: email.message.Message) -> bool:
    """Whether a part is marked as an attachment by its sender.

    The disposition itself decides, not the header text: an inline
    part named "attachment-notes.txt" is still the body.
    """
    return part.get_content_disposition() == "attachment"


def _estimate_attachment_size(part: email.message.Message) -> int:
    """Estimate decoded attachment size without full MIME decode.

    Avoids allocating the full decoded binary during indexing by
    computing the size from the encoded payload and transfer encoding.

    Strategy:
    1. Use ``Content-Length`` header if present (rare but exact).
    2. Compute from encoded payload length and encoding type:
       - base64 → ``(clean_len * 3) // 4``
       - quoted-printable / 7bit / 8bit → encoded length (≈ decoded)
    3. Fallback to 0.
    """
    # 1. Explicit Content-Length header (rare but exact)
    cl = part.get("Content-Length")
    if cl:
        try:
            return int(cl)
        except (ValueError, TypeError):
            pass

    # 2. Compute from encoded payload
    raw = part.get_payload(decode=False)
    if not raw or not isinstance(raw, str):
        return 0

    encoding = (part.get("Content-Transfer-Encoding") or "").lower().strip()

    if encoding == "base64":
        # Compute clean length without intermediate copies. (#81)
        # `str.count` iterates but allocates nothing; chained
        # `replace()` would allocate ~3x the payload size, e.g. ~80
        # MB of GC churn on a 20 MB attachment.
        whitespace = raw.count("\n") + raw.count("\r") + raw.count(" ")
        clean_len = len(raw) - whitespace
        if clean_len == 0:
            return 0
        # Count trailing '=' padding without rstrip() allocation.
        end = len(raw)
        while end > 0 and raw[end - 1] in " \n\r\t":
            end -= 1
        padding = 0
        while padding < end and raw[end - 1 - padding] == "=":
            padding += 1
        return (clean_len * 3) // 4 - padding
    else:
        # QP, 7bit, 8bit — encoded length ≈ decoded length
        return len(raw)


def _mime_part_numbers(
    msg: email.message.Message,
) -> dict[int, str]:
    """Map ``id(part)`` to MIME part-number strings.

    Top-level children of a multipart message are numbered
    ``"1"``, ``"2"``, etc.  Nested children use dot notation
    (``"2.1"``, ``"2.2"``), mirroring the subdirectory names
    Apple Mail uses under ``Attachments/<msg_id>/``.
    """
    result: dict[int, str] = {}

    def _children(part: email.message.Message) -> list[email.message.Message]:
        payload = part.get_payload()
        if not isinstance(payload, list):
            return []
        return [c for c in payload if isinstance(c, email.message.Message)]

    def _walk(part: email.message.Message, prefix: list[str]) -> None:
        if part.is_multipart():
            for i, child in enumerate(_children(part), 1):
                _walk(child, [*prefix, str(i)])
        else:
            result[id(part)] = ".".join(prefix)

    if msg.is_multipart():
        for i, child in enumerate(_children(msg), 1):
            _walk(child, [str(i)])
    else:
        result[id(msg)] = "1"

    return result


def _find_external_attachment(
    emlx_path: Path,
    msg_id: int,
    part_idx: int | str,
    filename: str,
) -> Path | None:
    """Find an externally-stored attachment on disk.

    Apple Mail stores external attachments for ``.partial.emlx``
    files in a sibling ``Attachments`` directory::

        .../Data/9/4/Messages/49461.partial.emlx
        .../Data/9/4/Attachments/49461/2/file.jpeg        (top-level)
        .../Data/9/4/Attachments/49461/2.2/file.pdf       (nested)

    Args:
        emlx_path: Path to the ``.emlx`` file.
        msg_id: Numeric message ID extracted from *emlx_path*.
        part_idx: MIME part number (e.g. ``2`` or ``"2.2"``),
            matching the subdirectory under ``Attachments/<msg_id>/``.
        filename: Target filename to look for.

    Returns:
        Path to the external file, or ``None`` if not found.
    """
    # Navigate: Messages/ -> parent -> Attachments/<msg_id>/
    attachments_dir = emlx_path.parent.parent / "Attachments" / str(msg_id)
    if not attachments_dir.is_dir():
        return None

    # Part sub-directories are 1-based: 2/, 3/, 4/, …
    # The part_idx we receive is already 1-based.
    part_dir = attachments_dir / str(part_idx)
    if not part_dir.is_dir():
        return None

    # Strategy 1: exact filename match
    # Guard against path traversal from untrusted MIME filenames
    # (e.g. filename="../../etc/passwd")
    candidate = part_dir / filename
    try:
        if not candidate.resolve().is_relative_to(part_dir.resolve()):
            return None
    except PermissionError:
        raise
    except (ValueError, OSError):
        return None
    if candidate.is_file():
        return candidate

    # Strategy 2: take the single file in the subdirectory
    # (each part subdir has exactly one file, sometimes with
    # a generic name like "Mail Attachment.jpeg").
    try:
        files = [f for f in part_dir.iterdir() if f.is_file()]
    except PermissionError:
        raise
    except OSError:
        return None

    if len(files) == 1:
        return files[0]

    return None


def _synthetic_inline_name(content_id: str, mime_type: str) -> str:
    """Build a stable filename for an inline part that has a
    Content-ID but no MIME filename (common in multipart/related
    HTML email — embedded logos, badges, marketing graphics).

    Both _extract_attachments() and get_attachment_content() derive
    the name from the same inputs, so the synthetic filename is
    addressable for retrieval. The cid is sanitized because it lands
    in a user-visible filename. (#86)
    """
    ext = mimetypes.guess_extension(mime_type) or ""
    safe_cid = re.sub(r"[^A-Za-z0-9._-]", "_", content_id)
    # Content-IDs often already carry an extension (e.g.
    # "logo.png") — appending the mime ext would double it
    # ("inline_logo.png.png"). Skip when the cid's own suffix
    # already maps to the same mime type.
    guessed, _ = mimetypes.guess_type(safe_cid)
    if guessed == mime_type:
        ext = ""
    return f"inline_{safe_cid}{ext}"


def _extract_attachments(
    msg: email.message.Message,
    *,
    emlx_path: Path | None = None,
) -> list[AttachmentInfo]:
    """Extract attachment metadata from an email message.

    Walks MIME parts and collects non-inline, non-text parts
    (or inline parts with Content-ID, i.e. embedded images).

    When *emlx_path* is provided and the estimated size is 0
    (common for ``.partial.emlx`` with external attachments),
    the function tries to stat the external file to get an
    accurate size.

    Args:
        msg: Parsed email message
        emlx_path: Optional path to the ``.emlx`` file on
            disk, used to locate external attachments.

    Returns:
        List of AttachmentInfo with filename, mime_type,
        size, content_id
    """
    attachments: list[AttachmentInfo] = []

    if not msg.is_multipart():
        return attachments

    # Resolve msg_id once if we might need external lookup
    msg_id: int | None = None
    if emlx_path is not None:
        try:
            msg_id = extract_message_id(emlx_path)
        except ValueError:
            pass

    part_numbers = _mime_part_numbers(msg)

    for part in msg.walk():
        content_type = part.get_content_type()
        disposition = str(part.get("Content-Disposition") or "")

        # Skip multipart containers and plain text/html body
        if part.get_content_maintype() == "multipart":
            continue
        if content_type in ("text/plain", "text/html") and (
            "attachment" not in disposition.lower()
        ):
            continue

        content_id = part.get("Content-ID")
        if content_id:
            # Strip angle brackets: <cid123> → cid123
            content_id = content_id.strip("<>")

        filename = _part_filename(part)
        if not filename:
            if "attachment" not in disposition.lower() and not content_id:
                continue
            if content_id:
                # Inline part with Content-ID but no filename —
                # synthesize one so the part stays addressable. (#86)
                filename = _synthetic_inline_name(content_id, content_type)

        file_size = _estimate_attachment_size(part)

        # Fallback: stat external file for .partial.emlx
        if file_size == 0 and emlx_path is not None and msg_id is not None:
            part_number = part_numbers.get(id(part))
            # An empty/missing part number would route the lookup to the
            # Attachments root rather than a specific subdir (Path / "" ==
            # Path), silently returning the wrong file. Skip rather than
            # misroute.
            if part_number:
                ext = _find_external_attachment(
                    emlx_path,
                    msg_id,
                    part_number,
                    filename,
                )
                if ext is not None:
                    try:
                        file_size = ext.stat().st_size
                    except OSError:
                        pass

        attachments.append(
            AttachmentInfo(
                filename=filename,
                mime_type=content_type,
                file_size=file_size,
                content_id=content_id,
            )
        )

    return attachments


def _filename_key(name: str) -> str:
    """Filename reduced to what a caller can reliably retype.

    Case, runs of whitespace and Unicode composition differ between
    what a header carries and what a caller copies from a listing.
    """
    return " ".join(unicodedata.normalize("NFC", name).split()).lower()


def get_attachment_content(
    emlx_path: Path, target_filename: str
) -> tuple[bytes, str] | None:
    """
    Extract a specific attachment's content from an .emlx file.

    Args:
        emlx_path: Path to the .emlx file
        target_filename: Filename of the attachment to extract

    Returns:
        (raw_bytes, mime_type) tuple, or None if not found

    Raises:
        PermissionError: The email file exists but cannot be read
            (typically missing Full Disk Access). Distinct from the
            ``None`` "not found" return so callers can report the
            real cause (#109).
    """
    try:
        # stat() rather than an exists() pre-check: Path.exists()
        # returns False on EACCES, which would turn a permission
        # denial into "not found" before the read is even attempted.
        if emlx_path.stat().st_size > MAX_EMLX_SIZE:
            return None

        content = emlx_path.read_bytes()
        newline_idx = content.find(b"\n")
        if newline_idx == -1:
            return None

        byte_count = int(content[:newline_idx].strip())
        mime_start = newline_idx + 1
        mime_end = mime_start + byte_count
        msg = email.message_from_bytes(content[mime_start:mime_end])

        # Walk MIME parts, using MIME part numbers for
        # external-file fallback.
        part_numbers = _mime_part_numbers(msg)
        for part in msg.walk():
            ct = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")

            if part.get_content_maintype() == "multipart":
                continue
            if ct in ("text/plain", "text/html") and (
                "attachment" not in disp.lower()
            ):
                continue

            cid = part.get("Content-ID")
            if cid:
                cid = cid.strip("<>")

            fname = _part_filename(part)
            if not fname:
                if "attachment" not in disp.lower() and not cid:
                    continue
                if cid:
                    # Same synthetic name _extract_attachments()
                    # advertised for this part. (#86)
                    fname = _synthetic_inline_name(cid, ct)

            if _filename_key(fname) != _filename_key(target_filename):
                continue

            # Primary path: embedded MIME payload
            payload = _decoded_payload(part)
            if payload:
                return (payload, ct)

            # Fallback: external file on disk
            part_number = part_numbers.get(id(part))
            if part_number is None:
                continue
            result = _read_external_attachment(
                emlx_path,
                part_number,
                fname,
            )
            if result is not None:
                return result

        return None
    except PermissionError:
        raise
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _read_external_attachment(
    emlx_path: Path,
    part_number: int | str,
    target_filename: str,
) -> tuple[bytes, str] | None:
    """Read an external attachment file from disk.

    Helper for :func:`get_attachment_content` that locates
    and reads the external file stored alongside a
    ``.partial.emlx``.

    Args:
        emlx_path: Path to the ``.emlx`` file.
        part_number: MIME part number (e.g. ``2`` or ``"2.2"``).
        target_filename: Filename to find.

    Returns:
        ``(bytes, mime_type)`` or ``None``.
    """
    try:
        msg_id = extract_message_id(emlx_path)
    except ValueError:
        return None

    ext_path = _find_external_attachment(
        emlx_path,
        msg_id,
        part_number,
        target_filename,
    )
    if ext_path is None:
        return None

    try:
        if ext_path.stat().st_size > MAX_EMLX_SIZE:
            return None
        data = ext_path.read_bytes()
    except PermissionError:
        raise
    except OSError:
        return None

    mime_type, _ = mimetypes.guess_type(ext_path.name)
    if mime_type is None:
        mime_type = "application/octet-stream"
    return (data, mime_type)


# Maximum URL length to keep (skip tracking/redirect URLs)
_MAX_LINK_LENGTH = 200
# Schemes to skip
_SKIP_SCHEMES = frozenset(("mailto", "javascript", "tel", "sms", "data", "cid"))


@dataclass
class LinkInfo:
    """A hyperlink extracted from an email."""

    url: str
    text: str


def get_email_links(emlx_path: Path) -> list[LinkInfo]:
    """
    Extract hyperlinks from an email's HTML parts.

    Parses the MIME structure, finds text/html parts, and extracts
    ``<a href>`` links. Filters out mailto:, javascript:, and
    very long tracking URLs.

    Args:
        emlx_path: Path to the .emlx file

    Returns:
        List of LinkInfo with url and anchor text, deduplicated
        by URL.

    Raises:
        PermissionError: The email file exists but cannot be read
            (typically missing Full Disk Access). Distinct from the
            empty "no links" return so callers can report the real
            cause (#109).
    """
    try:
        # stat() rather than an exists() pre-check: Path.exists()
        # returns False on EACCES, which would turn a permission
        # denial into "no links" before the read is even attempted.
        if emlx_path.stat().st_size > MAX_EMLX_SIZE:
            return []

        content = emlx_path.read_bytes()
        newline_idx = content.find(b"\n")
        if newline_idx == -1:
            return []

        byte_count = int(content[:newline_idx].strip())
        mime_start = newline_idx + 1
        mime_end = mime_start + byte_count
        msg = email.message_from_bytes(content[mime_start:mime_end])

        return _extract_links_from_message(msg)
    except PermissionError:
        raise
    except (OSError, ValueError, UnicodeDecodeError):
        return []


def _extract_links_from_message(
    msg: email.message.Message,
) -> list[LinkInfo]:
    """Extract deduplicated links from HTML parts of a message."""
    try:
        from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
    except ImportError:
        return []

    seen_urls: set[str] = set()
    links: list[LinkInfo] = []

    parts = msg.walk() if msg.is_multipart() else [msg]

    for part in parts:
        if part.get_content_type() != "text/html":
            continue

        payload = _decoded_payload(part)
        if not payload:
            continue

        charset = part.get_content_charset() or "utf-8"
        try:
            html = payload.decode(charset, errors="replace")
        except (UnicodeDecodeError, LookupError):
            html = payload.decode("utf-8", errors="replace")

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
            soup = BeautifulSoup(html, "html.parser")

        for a_tag in soup.find_all("a", href=True):
            href = a_tag.get("href")
            if not isinstance(href, str):
                continue
            url = href.strip()
            if not url:
                continue

            # Skip unwanted schemes
            scheme = url.split(":", 1)[0].lower()
            if scheme in _SKIP_SCHEMES:
                continue

            # Skip very long tracking URLs
            if len(url) > _MAX_LINK_LENGTH:
                continue

            # Deduplicate by URL
            if url in seen_urls:
                continue
            seen_urls.add(url)

            text = a_tag.get_text(strip=True) or ""
            links.append(LinkInfo(url=url, text=text))

    return links


def scan_emlx_files(
    mail_dir: Path,
    exclude_mailboxes: set[str] | None = None,
    exclude_account_uuids: set[str] | None = None,
) -> Iterator[Path]:
    """
    Find all .emlx files in the Mail directory.

    Args:
        mail_dir: Path to ~/Library/Mail/V10/
        exclude_mailboxes: Mailbox names to skip (e.g. {"Drafts"}).
            Uses APPLE_MAIL_INDEX_EXCLUDE_MAILBOXES config if None.
        exclude_account_uuids: Account UUIDs (the on-disk folder names)
            to skip entirely. Must be pre-resolved by the caller from
            configured account *names* — this layer is JXA-free and the
            name↔UUID map only exists via JXA. None/empty = no account
            exclusion.

    Yields:
        Paths to .emlx files
    """
    if exclude_mailboxes is None:
        from ..config import get_index_exclude_mailboxes

        exclude_mailboxes = get_index_exclude_mailboxes()

    # Excluded names follow the resolver's rule (a name, or anything
    # below it, at any depth), so "Drafts" also leaves out
    # "[Gmail]/Drafts" — the same mailboxes a search would hide.
    wants = [normalize_mailbox(name) for name in exclude_mailboxes]
    # One answer per mailbox directory, not per file.
    excluded_dirs: dict[Path, bool] = {}

    # .emlx files are in: account-uuid/mailbox.mbox/Data/x/y/Messages/
    for emlx_path in mail_dir.rglob("*.emlx"):
        if exclude_account_uuids:
            parts = emlx_path.relative_to(mail_dir).parts
            # parts[0] is the account UUID directory.
            if parts and parts[0] in exclude_account_uuids:
                continue
        if wants:
            parent = emlx_path.parent
            excluded = excluded_dirs.get(parent)
            if excluded is None:
                _, mailbox = _infer_account_mailbox(emlx_path, mail_dir)
                excluded = excludes_mailbox(normalize_mailbox(mailbox), wants)
                excluded_dirs[parent] = excluded
            if excluded:
                continue

        yield emlx_path


def scan_all_emails(
    mail_dir: Path,
    exclude_account_uuids: set[str] | None = None,
) -> Iterator[dict]:
    """
    Scan all emails from the Mail directory.

    Every field comes from the ``.emlx`` file itself: headers and body
    via :func:`parse_emlx`, account and mailbox via
    :func:`_infer_account_mailbox` — the same derivation
    :func:`iter_disk_inventory` uses, so a build and a later sync agree
    on every row's identity.

    Args:
        mail_dir: Path to ~/Library/Mail/V10/
        exclude_account_uuids: Account UUIDs to skip entirely (see
            :func:`scan_emlx_files`). None/empty = no account exclusion.

    Yields:
        Email dicts with: id, account, mailbox, subject, sender,
        content, date_received, emlx_path, attachments
    """
    for emlx_path in scan_emlx_files(
        mail_dir, exclude_account_uuids=exclude_account_uuids
    ):
        try:
            parsed = parse_emlx(emlx_path)
        except Exception as e:
            logger.warning("Skipping corrupt file %s: %s", emlx_path, e)
            continue
        if not parsed:
            continue

        account, mailbox = _infer_account_mailbox(emlx_path, mail_dir)

        yield {
            "id": parsed.id,
            "account": account,
            "mailbox": mailbox,
            "subject": parsed.subject or "",
            "sender": parsed.sender or "",
            "content": parsed.content,
            "date_received": parsed.date_received,
            "emlx_path": str(emlx_path),
            "attachments": parsed.attachments or [],
        }


def iter_disk_inventory(
    mail_dir: Path,
    exclude_account_uuids: set[str] | None = None,
) -> Iterator[tuple[str, str, int, str]]:
    """Stream the disk inventory as `(account, mailbox, msg_id, path)` tuples.

    Streaming variant of `get_disk_inventory()`. Use when you don't need
    O(1) lookups and want bounded memory — e.g. bulk-loading into a
    SQL temp table for diffing.

    Yields tuples instead of building a full dict. Files with non-numeric
    or unparseable names are skipped silently. ``exclude_account_uuids``
    skips whole accounts (see :func:`scan_emlx_files`).
    """
    for message_dir in walk_message_dirs(
        mail_dir, exclude_account_uuids=exclude_account_uuids
    ):
        yield from message_dir.entries or ()


@dataclass(frozen=True)
class MessageDir:
    """One directory of the Mail store that holds message files.

    Attributes:
        path: The directory, as a string below the walked root
        mtime_ns: Its modification time when the walk reached it
        leaf: It holds no subdirectories, so its own modification time
            covers everything below it
        entries: ``(account, mailbox, message_id, path)`` per message
            file, or None when the caller's ``unchanged`` test passed
            and the directory was not listed
    """

    path: str
    mtime_ns: int
    leaf: bool
    entries: list[tuple[str, str, int, str]] | None


def walk_message_dirs(
    mail_dir: Path,
    exclude_account_uuids: set[str] | None = None,
    exclude_mailboxes: set[str] | None = None,
    unchanged: Callable[[str, int], bool] | None = None,
) -> Iterator[MessageDir]:
    """Walk the Mail store one directory at a time (#84).

    Yields the same files as :func:`iter_disk_inventory`, grouped by
    directory, with the same exclusions. Before a directory is listed,
    ``unchanged(path, mtime_ns)`` may claim it: it is then yielded with
    ``entries=None`` and not opened. Most of a store's files sit in
    directories that have not changed since the last sync, so a caller
    that remembers modification times avoids listing them.

    A claimed directory is not descended into; claim only directories
    recorded as leaves.

    Args:
        mail_dir: Path to ~/Library/Mail/V10/
        exclude_account_uuids: Account directories to skip entirely
        exclude_mailboxes: Mailbox names to skip (see
            :func:`scan_emlx_files`). Uses the configured value if None.
        unchanged: Test deciding whether a directory can be skipped
    """
    if exclude_mailboxes is None:
        from ..config import get_index_exclude_mailboxes

        exclude_mailboxes = get_index_exclude_mailboxes()
    wants = [normalize_mailbox(name) for name in exclude_mailboxes]
    root = str(mail_dir)

    try:
        top = list(os.scandir(root))
    except FileNotFoundError:
        return
    stack: list[tuple[str, int]] = []
    files_at_root = False
    for entry in top:
        if entry.is_dir(follow_symlinks=False):
            if exclude_account_uuids and entry.name in exclude_account_uuids:
                continue
            stack.append((entry.path, _mtime_ns(entry)))
        elif entry.name.endswith(".emlx"):
            files_at_root = True
    if files_at_root:
        stack.append((root, 0))

    while stack:
        path, mtime_ns = stack.pop()
        if unchanged is not None and path != root and unchanged(path, mtime_ns):
            yield MessageDir(path, mtime_ns, leaf=True, entries=None)
            continue

        names: list[str] = []
        leaf = True
        try:
            with os.scandir(path) as listing:
                for entry in listing:
                    if entry.name.endswith(".emlx"):
                        names.append(entry.name)
                    elif entry.is_dir(follow_symlinks=False):
                        leaf = False
                        if path != root:
                            stack.append((entry.path, _mtime_ns(entry)))
        except OSError:
            # Removed or made unreadable while walking: nothing to
            # report, and its rows then count as deleted.
            continue
        if not names:
            continue

        account, mailbox = _infer_account_mailbox(
            Path(path, names[0]), mail_dir
        )
        if wants and excludes_mailbox(normalize_mailbox(mailbox), wants):
            continue
        entries: list[tuple[str, str, int, str]] = []
        for name in names:
            try:
                msg_id = int(name.split(".")[0])
            except ValueError:
                continue
            entries.append((account, mailbox, msg_id, f"{path}/{name}"))
        if entries:
            yield MessageDir(path, mtime_ns, leaf=leaf, entries=entries)


def _mtime_ns(entry: os.DirEntry[str]) -> int:
    try:
        return entry.stat(follow_symlinks=False).st_mtime_ns
    except OSError:
        return 0


def get_disk_inventory(
    mail_dir: Path,
    exclude_account_uuids: set[str] | None = None,
) -> dict[tuple[str, str, int], str]:
    """
    Fast inventory of all emails on disk WITHOUT parsing content.

    This walks the filesystem and extracts (account, mailbox, message_id)
    from file paths. Much faster than scan_all_emails() since it doesn't
    read file content.

    Path structure:
        V10/[account-uuid]/[mailbox].mbox/Data/.../Messages/[id].emlx

    Args:
        mail_dir: Path to ~/Library/Mail/V10/
        exclude_account_uuids: Account UUIDs to skip entirely (see
            :func:`scan_emlx_files`). None/empty = no account exclusion.

    Returns:
        Dict mapping (account, mailbox, msg_id) -> emlx_path string
    """
    return {
        (account, mailbox, msg_id): path
        for account, mailbox, msg_id, path in iter_disk_inventory(
            mail_dir, exclude_account_uuids=exclude_account_uuids
        )
    }


def _infer_account_mailbox(emlx_path: Path, mail_dir: Path) -> tuple[str, str]:
    """
    Infer account and mailbox from .emlx file path.

    A mailbox hierarchy nests one .mbox per level, so the name spans every
    component up to the Data/ payload directory:

        V10/<uuid>/Ablage.mbox/Nebenkosten.mbox/<store-uuid>/Data/.../1.emlx
            -> ("<uuid>", "Ablage/Nebenkosten")

    IMAP accounts that nest below an INBOX. prefix have the same shape
    (INBOX.mbox/Junk.mbox/...) and yield "INBOX/Junk". Taking only the first
    .mbox collapses every child onto its outermost parent.

    Components are accumulated until Data/ so that a hierarchy expressed as
    plain directories (Work/Projects.mbox) keeps working, while the .mbox
    suffix is stripped per level and the per-mailbox store UUID that may sit
    between the leaf .mbox and Data/ is left out.

    Path structure:
        V10/account-uuid/[nested/]mailbox.mbox/[store-uuid/]Data/.../id.emlx
    """
    try:
        relative = emlx_path.relative_to(mail_dir)
        parts = relative.parts

        # First part is account UUID
        account = parts[0] if parts else "Unknown"

        components: list[str] = []
        saw_mbox = False
        for part in parts[1:]:
            # Data/ only ends the name after a .mbox: above the first one
            # it is a plain parent directory like any other.
            if part.endswith(".mbox"):
                components.append(part[:-5])
                saw_mbox = True
            elif saw_mbox:
                # Data/ payload, or the store UUID between the leaf .mbox
                # and Data/ — not a level.
                break
            else:
                # Plain parent directory above the first .mbox.
                components.append(part)

        mailbox = "/".join(components) if saw_mbox else "Unknown"

        return (account, mailbox)
    except ValueError:
        return ("Unknown", "Unknown")
