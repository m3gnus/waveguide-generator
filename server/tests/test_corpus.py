"""Design files WG has to keep opening and saving without changing them."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.design.textcfg import parse, serialize


TESTS = Path(__file__).resolve().parent
#: ATH's own configurations, and text designs saved by earlier WG releases.
#: ``docs-cfg-format-freeform`` is refused on opening; the FREEFORM corpus
#: freezes that refusal.
CORPUS = sorted(
    path
    for folder in (
        "fixtures/ath_core",
        "fixtures/ath_import_defaults",
        "fixtures/ath_scale",
        "fixtures/ath_v3_controls",
        "data/freeform_oldconfig_corpus/cases",
    )
    for path in (TESTS / folder).glob("*.cfg")
    if path.stem != "docs-cfg-format-freeform"
)


def corpus_id(path: Path) -> str:
    return path.stem


@pytest.mark.parametrize("path", CORPUS, ids=corpus_id)
def test_corpus_parse_validate_round_trip(path: Path) -> None:
    source = path.read_text()
    first = parse(source)
    emitted = serialize(first)
    second = parse(emitted)
    if first.migrations:
        # A design written in an older form is saved in the current one, once.
        assert not second.migrations
        assert serialize(second) == emitted
    else:
        assert emitted == source
    assert first.semantic_data() == second.semantic_data()

    canonical = serialize(first.design)
    assert parse(canonical).design.formula == first.design.formula


def test_the_corpus_covers_both_dialects_and_an_old_form() -> None:
    """The cases above are globbed, so say what an emptied folder would lose."""

    parsed = [parse(path.read_text()) for path in CORPUS]
    assert {(item.dialect, item.design.formula) for item in parsed} >= {
        ("ath", "OSSE"), ("ath", "R-OSSE"), ("mwg", "FREEFORM"),
    }
    assert any(item.migrations for item in parsed)
