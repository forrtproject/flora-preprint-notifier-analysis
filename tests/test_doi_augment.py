"""Unit tests for local-cache Protocol §7.1 DOI augmentation helpers."""
from __future__ import annotations

from pathlib import Path

from flora_analysis.doi_augment import (
    LocalDoiAugmenter,
    extract_raw_dois,
    raw_citation_passes_screen,
)


def test_raw_doi_extraction_and_screen():
    assert extract_raw_dois("See https://doi.org/10.1037/h0054651.") == ["10.1037/h0054651"]
    assert raw_citation_passes_screen("Stroop, J. R. (1935). Studies of interference.") is True
    assert raw_citation_passes_screen("Author (in press). Forthcoming study.") is True
    assert raw_citation_passes_screen("Running header noise without date") is False


def test_tei_vs_raw_conflict_prefers_unambiguous_raw_and_scores_candidates(tmp_path: Path):
    aug = LocalDoiAugmenter(cache_path=tmp_path / "cache.sqlite", mailto="test@example.org")
    # Stub doi_resolves without network
    aug.doi_resolves = lambda d: d == "10.1037/rawgood"  # type: ignore[method-assign]
    doi, src = aug.resolve_reference(
        {
            "doi": "10.1037/teibad",
            "raw_citation": "Smith (2020). Good paper. https://doi.org/10.1037/rawgood",
        }
    )
    assert doi == "10.1037/rawgood"
    assert src == "raw_citation"

    # Candidate scoring (exact title + year + author match passes threshold >= 70)
    doi2, src2 = aug._score_parsed_candidates(
        title="The developmental psychometrics of Big-Five self-reports",
        year=2008,
        journal="Journal of Personality and Social Psychology",
        authors=["Christopher Soto", "Oliver John"],
        raw_citation="Soto, C. J., & John, O. P. (2008). The developmental psychometrics of Big-Five self-reports.",
        candidates=[
            {
                "doi": "10.1037/0022-3514.94.4.718",
                "title": "The developmental psychometrics of Big-Five self-reports",
                "journal": "Journal of Personality and Social Psychology",
                "year": 2008,
                "authors": ["Christopher J. Soto", "Oliver P. John"],
            },
            {
                "doi": "10.9999/wrong",
                "title": "Completely unrelated title",
                "journal": "Other Journal",
                "year": 2008,
                "authors": ["Someone Else"],
            },
        ],
    )
    assert doi2 == "10.1037/0022-3514.94.4.718"
    assert src2 == "multi_method_parsed"

    # Crossref publisher-deposited DOIs bypass Handle API validation
    aug.doi_resolves = lambda d: (_ for _ in ()).throw(AssertionError("should not call doi_resolves"))  # type: ignore[method-assign]
    doi3, src3 = aug.resolve_reference({"doi": "10.1037/h0054651", "doi_source": "crossref_deposit"})
    assert doi3 == "10.1037/h0054651"
    assert src3 == "crossref_deposit"
    aug.close()


def test_outage_is_counted_and_never_cached_as_no_doi(tmp_path: Path, monkeypatch):
    class Resp:
        status_code, text, headers = 429, "", {}

    monkeypatch.setattr("flora_analysis.doi_augment.time.sleep", lambda s: None)
    aug = LocalDoiAugmenter(cache_path=tmp_path / "cache.sqlite")
    aug._get = lambda url, **kw: Resp()  # type: ignore[method-assign]
    assert aug.doi_resolves("10.1000/x") is False and aug.fetch_apa_citation("10.1000/x") == ""
    assert aug.failed_lookups == 2
    Resp.status_code, Resp.text = 200, "Smith (2020). Title."
    Resp.json = lambda self: {"responseCode": 1}
    assert aug.doi_resolves("10.1000/x") is True
    assert aug.fetch_apa_citation("10.1000/x") == "Smith (2020). Title."
    assert aug.failed_lookups == 2


def test_openalex_is_searched_only_for_references_that_could_be_a_target(tmp_path: Path):
    aug = LocalDoiAugmenter(cache_path=tmp_path / "cache.sqlite")
    searched = []
    aug._query_crossref_biblio = aug._query_crossref_structured = lambda *a, **k: []  # type: ignore[method-assign]
    aug._query_openalex = lambda *, title, year: searched.append(title) or []  # type: ignore[method-assign]
    refs = [{"title": t, "raw_citation": f"Doe (1999). {t}."} for t in
            ("The chameleon effect: the perception behavior link", "Working memory and attention in ageing")]
    target = ["The chameleon effect: The perception\u2013behavior link and social interaction"]
    for ref in refs:
        aug.resolve_reference(ref, target)
    assert searched == [refs[0]["title"]]
    for ref in refs:
        aug.resolve_reference(ref)
    assert len(searched) == 3
