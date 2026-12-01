"""The golden corpus: sample .emlx files and the row each must give.

Two indexers write the same index: this package and the Swift helper
in ``helper/``. A message must produce the same row whichever one
indexed it. This module is the shared reference: it builds a set of
.emlx files that exercise the parser's rules, and records what
``parse_emlx`` returns for each in ``expected.json``. The Python tests
check that the checked-in files are current; the Swift tests check
that the helper's parser gives the same answers.

Regenerate after changing the parser or adding a case::

    uv run python -m tests.golden.generate
"""

from __future__ import annotations

import base64
import json
import plistlib
import shutil
from pathlib import Path

from apple_mail_mcp.index.disk import EmlxParseError, parse_emlx

HERE = Path(__file__).resolve().parent
CORPUS = HERE / "corpus"
EXPECTED = HERE / "expected.json"

# Apple's flags bitmask: bit 0 read, bit 4 flagged.
READ = 1
FLAGGED = 1 << 4


def _plist(flags: int = READ, date_received: float | None = None) -> bytes:
    data: dict[str, object] = {"flags": flags}
    if date_received is not None:
        data["date-received"] = date_received
    return plistlib.dumps(data)


def _emlx(mime: bytes, plist: bytes | None = None) -> bytes:
    """An .emlx file: byte count line, the message, Apple's footer."""
    return f"{len(mime)}\n".encode() + mime + (plist or _plist())


def _msg(headers: list[str], body: bytes = b"Body.\n") -> bytes:
    return "\n".join(headers).encode() + b"\n\n" + body


BASE = [
    "From: Ana Pop <ana@example.com>",
    "To: Dan <dan@example.com>",
    "Date: Tue, 03 Mar 2026 10:15:00 +0200",
    "Message-ID: <1@example.com>",
]

PNG = base64.encodebytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 150)


def _cases() -> dict[str, dict[str, bytes]]:
    """Case name → {file name relative to the case folder: bytes}."""
    c: dict[str, dict[str, bytes]] = {}

    def one(name: str, mime: bytes, plist: bytes | None = None) -> None:
        c[name] = {"Messages/100.emlx": _emlx(mime, plist)}

    # ── headers ──────────────────────────────────────────────────────
    one("plain_ascii", _msg([*BASE, "Subject: Hello there"]))
    one(
        "subject_base64_utf8",
        _msg([*BASE, "Subject: =?UTF-8?B?QnVuxIMgeml1YSDwn5iA?="]),
    )
    one(
        "subject_q_latin1",
        _msg([*BASE, "Subject: =?ISO-8859-1?Q?Caf=E9_cr=E8me?= menu"]),
    )
    one(
        "subject_split_words",
        _msg(
            [
                *BASE,
                "Subject: =?UTF-8?B?w47DrnTDosOu?=",
                " =?UTF-8?B?IMiZaSDIm8SD?= done",
            ]
        ),
    )
    one(
        "subject_split_multibyte",
        # One character cut across two encoded words.
        _msg([*BASE, "Subject: =?UTF-8?B?4pyT4g==?= =?UTF-8?B?nJM=?="]),
    )
    one(
        "subject_raw_utf8",
        "\n".join([*BASE, "Subject: Știri și ofertă"]).encode()
        + b"\n\nBody.\n",
    )
    one(
        "subject_raw_latin1",
        "\n".join(BASE).encode() + b"\nSubject: Caf\xe9 cr\xe8me\n\nBody.\n",
    )
    one(
        "subject_bad_encoded_word",
        _msg([*BASE, "Subject: =?UTF-8?B?!!notbase64!!?= tail"]),
    )
    one(
        "subject_unknown_charset",
        _msg([*BASE, "Subject: =?x-nope?Q?abc=20def?="]),
    )
    one(
        "subject_folded",
        _msg([*BASE, "Subject: A long subject", "\tthat continues", " here"]),
    )
    one("subject_missing", _msg(BASE))
    one(
        "sender_encoded_name",
        _msg(
            [
                "From: =?UTF-8?Q?=C8=98tefan_Ionescu?= <stefan@example.com>",
                *BASE[1:],
                "Subject: Name",
            ]
        ),
    )
    one(
        "sender_quoted_name",
        _msg(
            [
                'From: "Pop, Ana (Sales)" <ana@example.com>',
                *BASE[1:],
                "Subject: Quoted",
            ]
        ),
    )
    one(
        "sender_bare_address",
        _msg(["From: ana@example.com", *BASE[1:], "Subject: Bare"]),
    )
    one("sender_missing", _msg([*BASE[1:], "Subject: No sender"]))
    one(
        "crlf_line_endings",
        "\r\n".join([*BASE, "Subject: CRLF"]).encode()
        + b"\r\n\r\nLine one.\r\nLine two.\r\n",
    )

    # ── dates ────────────────────────────────────────────────────────
    one(
        "date_from_received",
        _msg(
            [
                "Received: from mx.example.com by mail.example.com",
                "\twith ESMTP id abc; Wed, 04 Mar 2026 08:00:01 -0500",
                "Received: from a by b; Wed, 04 Mar 2026 07:59:00 -0500",
                *BASE,
                "Subject: Received wins",
            ]
        ),
    )
    one(
        "date_from_date_header",
        _msg([*BASE, "Subject: Date header"]),
        _plist(date_received=1_772_500_000),
    )
    one(
        "date_utc_zone_name",
        _msg(
            [
                BASE[0],
                BASE[1],
                "Date: Tue, 03 Mar 2026 10:15:00 GMT",
                "Subject: GMT",
            ]
        ),
    )
    one(
        "date_minus_zero_zone",
        _msg(
            [
                BASE[0],
                BASE[1],
                "Date: Tue, 03 Mar 2026 10:15:00 -0000",
                "Subject: Unknown zone",
            ]
        ),
    )
    one(
        "date_no_weekday_no_seconds",
        _msg(
            [BASE[0], BASE[1], "Date: 3 Mar 2026 10:15 +0530", "Subject: Short"]
        ),
    )
    one(
        "date_with_comment",
        _msg(
            [
                BASE[0],
                BASE[1],
                "Date: Tue, 03 Mar 2026 10:15:00 +0100 (CET)",
                "Subject: Comment",
            ]
        ),
    )
    one(
        "date_unparseable_uses_plist",
        _msg([BASE[0], BASE[1], "Date: sometime soon", "Subject: Bad date"]),
        _plist(date_received=1_772_500_000),
    )
    one(
        "date_unparseable_no_plist",
        _msg([BASE[0], BASE[1], "Date: sometime soon", "Subject: Raw date"]),
    )
    one(
        "date_missing_uses_plist_float",
        _msg([BASE[0], BASE[1], "Subject: No date"]),
        _plist(date_received=1_772_500_000.25),
    )
    one("date_missing_everywhere", _msg([BASE[0], BASE[1], "Subject: None"]))
    one(
        "date_received_unparseable_falls_to_date",
        _msg(
            [
                "Received: from a by b; not a date",
                *BASE,
                "Subject: Bad received",
            ]
        ),
    )

    # ── bodies ───────────────────────────────────────────────────────
    one(
        "body_quoted_printable_latin1",
        _msg(
            [
                *BASE,
                "Subject: QP",
                "Content-Type: text/plain; charset=iso-8859-1",
                "Content-Transfer-Encoding: quoted-printable",
            ],
            b"Caf=E9 cr=E8me is =\nserved.\nTrailing=20\n",
        ),
    )
    one(
        "body_base64_utf8",
        _msg(
            [
                *BASE,
                "Subject: B64",
                'Content-Type: text/plain; charset="utf-8"',
                "Content-Transfer-Encoding: base64",
            ],
            base64.encodebytes("Bună ziua, lume! 😀\nA doua linie.\n".encode()),
        ),
    )
    one(
        "body_8bit_no_charset",
        "\n".join([*BASE, "Subject: 8bit"]).encode()
        + "\n\nȘtiri fără charset.\n".encode(),
    )
    one(
        "body_unknown_charset",
        _msg(
            [*BASE, "Subject: Odd", "Content-Type: text/plain; charset=x-nope"],
            "Text în UTF-8.\n".encode(),
        ),
    )
    one(
        "body_windows_1252",
        _msg(
            [
                *BASE,
                "Subject: 1252",
                "Content-Type: text/plain; charset=windows-1252",
            ],
            b"Price: 5\x80 \x93quoted\x94 \x96 dash\n",
        ),
    )
    one(
        "body_koi8_r",
        _msg(
            [
                *BASE,
                "Subject: KOI8",
                "Content-Type: text/plain; charset=koi8-r",
            ],
            "Привет, мир\n".encode("koi8-r"),
        ),
    )
    one(
        "body_iso_2022_jp",
        _msg(
            [
                *BASE,
                "Subject: JP",
                "Content-Type: text/plain; charset=iso-2022-jp",
            ],
            "こんにちは世界\n".encode("iso-2022-jp"),
        ),
    )
    one(
        "body_gb2312",
        _msg(
            [*BASE, "Subject: CN", "Content-Type: text/plain; charset=gb2312"],
            "你好世界\n".encode("gb2312"),
        ),
    )
    one(
        "body_invalid_utf8",
        _msg(
            [*BASE, "Subject: Bad", "Content-Type: text/plain; charset=utf-8"],
            b"ok \xff\xfe bad \xc3 end\n",
        ),
    )
    one("body_empty", _msg([*BASE, "Subject: Empty"], b""))
    one(
        "body_whitespace_kept",
        _msg(
            [*BASE, "Subject: Spaces"],
            b"  Indented   text\n\n\n\nAfter   blank lines  \n",
        ),
    )

    def html(name: str, markup: str, extra: list[str] | None = None) -> None:
        one(
            name,
            _msg(
                [
                    *BASE,
                    f"Subject: {name}",
                    "Content-Type: text/html; charset=utf-8",
                    *(extra or []),
                ],
                markup.encode(),
            ),
        )

    html(
        "html_simple",
        "<html><head><title>T</title><style>p{color:red}</style></head>"
        "<body><h1>Title</h1><p>First <b>bold</b> para.</p>"
        "<p>Second&nbsp;para &amp; more &lt;tag&gt; &#233; &#x1F600;</p>"
        "<script>alert(1)</script></body></html>\n",
    )
    html(
        "html_breaks_and_lists",
        "<body>Line one<br>Line two<br/>Line three"
        "<ul><li>One</li><li>Two</li></ul>"
        "<div>Block <span>inline</span> text</div></body>\n",
    )
    html(
        "html_table",
        "<body><table><tr><td>A1</td><td>B1</td></tr>"
        "<tr><td>A2</td><td>  B2  </td></tr></table></body>\n",
    )
    html(
        "html_whitespace",
        "<body>\n  <p>  Spaced    out   text  </p>\n\n\n  <p>\n"
        "Next\n\n\nlines</p>\n   \n</body>\n",
    )
    html("html_no_body_tag", "<p>Just a <i>fragment</i></p><p>Two</p>\n")
    html("html_only_script", "<body><script>var x = 1;</script></body>\n")
    html(
        "html_comment_and_hidden",
        "<body><!-- a comment --><p>Seen</p>"
        '<div style="display:none">Hidden text</div>'
        "<noscript>No script</noscript><textarea>Area</textarea></body>\n",
    )
    html(
        "html_links_and_images",
        '<body><a href="https://example.com/x">Link text</a> '
        '<img src="cid:a" alt="Alt text"> after</body>\n',
    )
    html(
        "html_unclosed_tags",
        "<body><p>One<p>Two<div>Three<b>bold<i>both</b>odd</i>\n",
    )
    html(
        "html_quoted_printable",
        "<body><p>Caf=C3=A9 =E2=80=93 dash</p><p>soft =\nbreak</p></body>\n",
        ["Content-Transfer-Encoding: quoted-printable"],
    )
    html("html_pre", "<body><pre>  keep\n    these\n\n  lines</pre></body>\n")

    # ── multipart ────────────────────────────────────────────────────
    def multipart(
        name: str, kind: str, parts: bytes, boundary: str = "BB"
    ) -> None:
        one(
            name,
            _msg(
                [
                    *BASE,
                    f"Subject: {name}",
                    f'Content-Type: multipart/{kind}; boundary="{boundary}"',
                ],
                parts,
            ),
        )

    multipart(
        "alternative_plain_wins",
        "alternative",
        b"--BB\nContent-Type: text/plain; charset=utf-8\n\nPlain version.\n"
        b"--BB\nContent-Type: text/html; charset=utf-8\n\n"
        b"<body><p>HTML version.</p></body>\n--BB--\n",
    )
    multipart(
        "alternative_html_only_payload",
        "alternative",
        b"--BB\nContent-Type: text/plain\n\n"
        b"--BB\nContent-Type: text/html\n\n<body><p>Only HTML.</p></body>\n"
        b"--BB--\n",
    )
    multipart(
        "mixed_two_plain_parts",
        "mixed",
        b"--BB\nContent-Type: text/plain\n\nFirst part.\n"
        b"--BB\nContent-Type: text/plain\n\nSecond part.\n--BB--\n",
    )
    multipart(
        "mixed_attachment",
        "mixed",
        b"--BB\nContent-Type: text/plain\n\nSee attached.\n"
        b'--BB\nContent-Type: image/png; name="logo.png"\n'
        b'Content-Disposition: attachment; filename="logo.png"\n'
        b"Content-Transfer-Encoding: base64\n\n" + PNG + b"--BB\n"
        b"Content-Type: application/pdf\n"
        b"Content-Disposition: attachment;\n"
        b" filename*=UTF-8''raport%20%C8%99i%20anex%C4%83.pdf\n"
        b"Content-Length: 4321\n\n%PDF-1.4 stub\n--BB--\n",
    )
    multipart(
        "mixed_encoded_filename",
        "mixed",
        b"--BB\nContent-Type: text/plain\n\nNames.\n"
        b"--BB\nContent-Type: text/csv\n"
        b"Content-Disposition: attachment;\n"
        b' filename="=?UTF-8?B?ZmnImWllci5jc3Y=?="\n\na,b\n1,2\n'
        b"--BB\nContent-Type: application/octet-stream\n"
        b"Content-Disposition: attachment;\n"
        b' filename*0="a very long ";\n filename*1="file name.bin"\n\n'
        b"xyz\n--BB--\n",
    )
    multipart(
        "related_inline_image",
        "related",
        b"--BB\nContent-Type: text/html\n\n"
        b'<body><p>Logo: <img src="cid:logo@x"></p></body>\n'
        b"--BB\nContent-Type: image/png\nContent-ID: <logo@x>\n"
        b"Content-Transfer-Encoding: base64\n\n" + PNG + b"--BB\n"
        b"Content-Type: image/jpeg\nContent-ID: <photo.jpg@x>\n"
        b"Content-Disposition: inline\n"
        b"Content-Transfer-Encoding: base64\n\n" + PNG + b"--BB--\n",
    )
    multipart(
        "nested_mixed_alternative",
        "mixed",
        b"--BB\nContent-Type: multipart/alternative; boundary=CC\n\n"
        b"--CC\nContent-Type: text/plain\n\nInner plain.\n"
        b"--CC\nContent-Type: text/html\n\n<b>Inner html</b>\n--CC--\n"
        b"--BB\nContent-Type: text/plain\n"
        b'Content-Disposition: attachment; filename="notes.txt"\n\n'
        b"Attached text.\n"
        b"--BB\nContent-Type: application/zip\n"
        b"Content-Disposition: attachment\n\nPK\n--BB--\n",
    )
    multipart(
        "nested_rfc822",
        "mixed",
        b"--BB\nContent-Type: text/plain\n\nForwarding.\n"
        b"--BB\nContent-Type: message/rfc822\n\n"
        b"From: x@example.com\nSubject: Inner\n\nInner body.\n--BB--\n",
    )
    multipart(
        "missing_closing_boundary",
        "mixed",
        b"--BB\nContent-Type: text/plain\n\nNo end marker.\n"
        b"--BB\nContent-Type: text/plain\n\nStill parsed.\n",
    )
    multipart(
        "preamble_and_epilogue",
        "mixed",
        b"This is a preamble.\n--BB\nContent-Type: text/plain\n\nReal.\n"
        b"--BB--\nThis is an epilogue.\n",
    )
    multipart(
        "boundary_never_appears",
        "mixed",
        b"Just text with no boundary lines at all.\n",
    )
    multipart(
        "html_part_attachment_disposition",
        "mixed",
        b"--BB\nContent-Type: text/html\n"
        b'Content-Disposition: attachment; filename="page.html"\n\n'
        b"<p>attached page</p>\n"
        b"--BB\nContent-Type: text/html\n\n<p>Shown body</p>\n--BB--\n",
    )
    multipart(
        "crlf_multipart",
        "alternative",
        b"--BB\r\nContent-Type: text/plain\r\n\r\nCRLF plain.\r\n"
        b"--BB\r\nContent-Type: text/html\r\n\r\n<p>x</p>\r\n--BB--\r\n",
    )

    # ── file shape ───────────────────────────────────────────────────
    c["no_byte_count_line"] = {"Messages/100.emlx": b"not an emlx file"}
    c["byte_count_not_a_number"] = {
        "Messages/100.emlx": b"abc\nFrom: a@example.com\n\nBody\n"
    }
    c["byte_count_past_end"] = {
        "Messages/100.emlx": b"99999\n" + _msg([*BASE, "Subject: Short"])
    }
    c["empty_file"] = {"Messages/100.emlx": b""}
    c["no_plist_footer"] = {
        "Messages/100.emlx": (lambda m: f"{len(m)}\n".encode() + m)(
            _msg([*BASE, "Subject: No footer"])
        )
    }
    c["broken_plist_footer"] = {
        "Messages/100.emlx": (
            lambda m: f"{len(m)}\n".encode() + m + b"<?xml garbage"
        )(_msg([BASE[0], BASE[1], "Subject: Broken footer"]))
    }
    one(
        "flags_unread_flagged", _msg([*BASE, "Subject: Flags"]), _plist(FLAGGED)
    )

    partial_mime = _msg(
        [
            *BASE,
            "Subject: Partial",
            'Content-Type: multipart/mixed; boundary="BB"',
        ],
        b"--BB\nContent-Type: text/plain\n\nBody of a partial.\n"
        b"--BB\nContent-Type: application/pdf\n"
        b'Content-Disposition: attachment; filename="big.pdf"\n'
        b"Content-Transfer-Encoding: base64\n\n\n"
        b"--BB\nContent-Type: image/png\n"
        b'Content-Disposition: attachment; filename="renamed.png"\n'
        b"Content-Transfer-Encoding: base64\n\n\n--BB--\n",
    )
    c["partial_external_attachments"] = {
        "Messages/200.partial.emlx": _emlx(partial_mime),
        "Attachments/200/2/big.pdf": b"%PDF" + b"x" * 996,
        "Attachments/200/3/other-name.png": b"p" * 55,
    }
    return c


def _outcome(path: Path) -> dict[str, object]:
    try:
        parsed = parse_emlx(path)
    except EmlxParseError as e:
        return {"outcome": "error", "error_type": type(e.cause).__name__}
    if parsed is None:
        return {"outcome": "none"}
    return {
        "outcome": "row",
        "row": {
            "message_id": parsed.id,
            "subject": parsed.subject,
            "sender": parsed.sender,
            "content": parsed.content,
            "date_received": parsed.date_received,
            "read": parsed.read,
            "flagged": parsed.flagged,
            "attachments": [
                {
                    "filename": a.filename,
                    "mime_type": a.mime_type,
                    "file_size": a.file_size,
                    "content_id": a.content_id,
                }
                for a in (parsed.attachments or [])
            ],
        },
    }


def corpus_files() -> dict[str, bytes]:
    """Every corpus file, as a path relative to ``corpus/`` → bytes."""
    return {
        f"{name}/{rel}": data
        for name, files in _cases().items()
        for rel, data in files.items()
    }


def write_corpus(root: Path) -> None:
    if root.exists():
        shutil.rmtree(root)
    for rel, data in corpus_files().items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def expected(root: Path) -> list[dict[str, object]]:
    """What ``parse_emlx`` gives for each case under ``root``."""
    out = []
    for name, files in _cases().items():
        rel = next(r for r in files if r.endswith(".emlx"))
        out.append(
            {
                "case": name,
                "file": f"{name}/{rel}",
                **_outcome(root / name / rel),
            }
        )
    return out


def expected_json(root: Path) -> str:
    return json.dumps(expected(root), indent=1, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    write_corpus(CORPUS)
    EXPECTED.write_text(expected_json(CORPUS), encoding="utf-8")
    print(f"{len(_cases())} cases written to {CORPUS}")
