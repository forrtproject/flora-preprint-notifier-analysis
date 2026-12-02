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
