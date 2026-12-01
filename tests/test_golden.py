"""The golden corpus on disk matches what this package produces.

``tests/golden/corpus`` and ``tests/golden/expected.json`` are checked
in because the Swift helper's tests read them. These tests fail when
either has drifted from ``tests/golden/generate.py`` or from the
parser, which is the cue to regenerate and bring the helper along::

    uv run python -m tests.golden.generate
"""

from __future__ import annotations

from pathlib import Path

from tests.golden import generate


def _on_disk(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_corpus_files_are_current():
    assert _on_disk(generate.CORPUS) == generate.corpus_files()


def test_expected_rows_are_current():
    assert generate.EXPECTED.read_text(encoding="utf-8") == (
        generate.expected_json(generate.CORPUS)
    )


def test_corpus_covers_every_outcome():
    outcomes = {case["outcome"] for case in generate.expected(generate.CORPUS)}
    assert {"row", "none"} <= outcomes
