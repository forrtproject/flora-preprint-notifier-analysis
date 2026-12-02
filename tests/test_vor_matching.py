"""Candidate published versions: keep anything a reviewer should see, drop clear non-matches."""
from __future__ import annotations

import datetime as dt

from flora_analysis.vor_matching import assess_candidate, drop_redundant, is_possible_vor_doi, norm_surnames

TITLE = "Does ego depletion replicate across twenty laboratories"
AUTHORS = ["Müller", "van den Berg", "O'Neil"]


def assess(**kw):
    base = dict(source="crossref_search", preprint_titles=[TITLE], preprint_authors=AUTHORS,
                first_version_date=dt.date(2026, 1, 10), cand_title=TITLE, cand_authors=["Muller", "Berg"],
                cand_date=dt.date(2026, 8, 1))
    return assess_candidate(**{**base, **kw})


def test_same_title_and_authors_is_near_certain_despite_accents_and_particles():
    assert norm_surnames(AUTHORS) >= {"muller", "berg"}
    assert assess().tier == "A"


def test_same_title_by_other_authors_is_dropped():
    assert assess(cand_authors=["Smith", "Jones"]).tier == ""


def test_retitled_paper_is_kept_when_authors_or_abstract_match():
    new = "Ego depletion: A replication across twenty laboratories"
    assert assess(cand_title=new).tier in {"A", "B"}
    text = "We tested whether self control effort reduces later performance in twenty laboratories. " * 4
    assert assess(cand_title="Self-control under scrutiny", preprint_abstract=text, cand_abstract=text).tier == "A"


def test_linked_doi_is_never_dropped():
    assert assess(source="osf_linked_doi", cand_title="Something else", cand_authors=["Smith"]).tier == "B"


def test_earlier_publication_is_only_kept_as_possible_postprint():
    early = dt.date(2025, 6, 1)
    assert assess(cand_date=early).tier == "B"
    assert assess(cand_date=early, cand_title="Ego depletion and self control in children").tier == ""


def test_corrections_and_preprint_dois_are_not_published_versions():
    assert assess(cand_title="Correction to: " + TITLE).tier == ""
    assert not is_possible_vor_doi("10.31234/osf.io/abcde_v1")
    assert is_possible_vor_doi("10.1037/edu0001042")


def test_near_certain_match_hides_weaker_search_hits_but_not_linked_ones():
    rows = [{"tier": "A", "candidate_source": "crossref_search"}, {"tier": "B", "candidate_source": "crossref_search"},
            {"tier": "B", "candidate_source": "osf_linked_doi"}]
    assert drop_redundant(rows) == [rows[0], rows[2]]
    assert drop_redundant(rows[1:2]) == rows[1:2]
