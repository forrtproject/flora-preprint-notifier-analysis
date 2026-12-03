"""A preprint or accepted manuscript must never be taken for the published version."""
from __future__ import annotations

from flora_analysis import fulltext
from flora_analysis.fulltext import classify_vor_text

DOI, JOURNAL = "10.1037/edu0001042", "Journal of Educational Psychology"


def check(text: str) -> str:
    return classify_vor_text(text, vor_doi=DOI, journal=JOURNAL)


def test_typeset_article_is_published():
    assert check(f"{JOURNAL}\n© 2026 American Psychological Association\nhttps://doi.org/10.1037/ edu0001042") == "published"


def test_preprint_is_not_published_even_if_it_names_the_journal():
    assert check(f"PsyArXiv preprint. Submitted for publication to {JOURNAL}. © The authors") == "preprint"


def test_preprint_that_links_to_the_published_version_goes_to_review():
    assert check(f"PsyArXiv preprint. Published in {JOURNAL}, https://doi.org/{DOI} © The authors") == "unknown"


def test_letter_spaced_running_head_counts_but_one_word_journals_do_not():
    assert check("J o u r n a l of Educational Psych ology  Copyright © 2026") == "published"
    assert classify_vor_text("How emotion works. © 2026 The authors", vor_doi=DOI, journal="Emotion") == "unknown"


def test_accepted_manuscript_is_not_published():
    assert check(f"Accepted manuscript, {JOURNAL}, https://doi.org/{DOI} © 2026 APA") == "accepted_manuscript"
    assert check(f"Journal Pre-proof {JOURNAL} {DOI} © 2026 Elsevier. Received 1 May, accepted 2 June") == "accepted_manuscript"


def test_taylor_and_francis_licence_line_does_not_make_an_accepted_manuscript():
    assert check(f"{JOURNAL} https://doi.org/{DOI} © 2026 The Author(s). The terms on which this article has been published "
                 "allow the posting of the Accepted Manuscript in a repository") == "published"


def test_unmarked_text_is_unknown():
    assert check("A study of reading. Jane Doe, University of X") == "unknown"


def test_conference_abstract_goes_to_review(monkeypatch, tmp_path):
    front = f"{JOURNAL} © 2026 https://doi.org/{DOI} Retrieval practice in higher education"
    kw = dict(vor_doi=DOI, title="Retrieval Practice in Higher Education", journal=JOURNAL)
    monkeypatch.setattr(fulltext, "pdf_text", lambda path, first, last: front if first == 1 else "")
    assert fulltext.classify_vor_pdf(tmp_path / "x.pdf", **kw) == "short_document"
    monkeypatch.setattr(fulltext, "pdf_text", lambda path, first, last: front)
    assert fulltext.classify_vor_pdf(tmp_path / "x.pdf", **kw) == "published"
    assert fulltext.classify_vor_pdf(tmp_path / "x.pdf", **{**kw, "title": "Class composition and interest"}) == "title_not_found"


def test_missing_results_stop_the_grobid_stage(tmp_path, monkeypatch):
    pdfs, tei = tmp_path / "pdfs", tmp_path / "tei"
    pdfs.mkdir(), tei.mkdir()
    (pdfs / "a.pdf").write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(fulltext, "my_grobid_cmd", lambda: "/usr/bin/true")
    try:
        fulltext.run_my_grobid(pdfs, tei)
    except SystemExit as exc:
        assert "1 PDFs" in str(exc)
    else:
        raise AssertionError("a PDF without a result must not pass silently")
    (tei / "results.json").write_text('[{"id": "a", "status": "parse_failed"}]')
    fulltext.run_my_grobid(pdfs, tei)
