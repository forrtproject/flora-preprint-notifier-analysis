"""Unit tests for follow-up version selection, cutoff, postprint/withdrawal rules, and drop checks."""
from __future__ import annotations

import datetime as dt

from flora_analysis.common import earliest_crossref_public_date
from flora_analysis.followup_logic import (
    bibliography_completeness_ok,
    classify_followup_document,
    find_fuzzy_citation_match,
)

CUTOFF = dt.datetime(2027, 3, 7, 23, 59, 59, tzinfo=dt.timezone.utc)


def test_earliest_crossref_public_date_prefers_online_first():
    work = {
        "published-online": {"date-parts": [[2026, 2, 14]]},
        "published-print": {"date-parts": [[2026, 9, 1]]},
        "issued": {"date-parts": [[2026, 2, 14]]},
    }
    day, field = earliest_crossref_public_date(work)
    assert day == dt.date(2026, 2, 14)
    assert field == "published-online"

    # Year-only [2026] must NOT pad to 2026-01-01 and beat a real day-precision date in 2026!
    work_year_only = {
        "published": {"date-parts": [[2026]]},
        "created": {"date-parts": [[2026, 6, 18]]},
    }
    day2, field2 = earliest_crossref_public_date(work_year_only)
    assert day2 == dt.date(2026, 6, 18)
    assert field2 == "created"


def test_postprint_excluded_when_online_first_precedes_baseline():
    dec = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[{"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z"}],
        crossref_check_ok=True,
        confirmed_vor_doi="10.1000/postprint",
        confirmed_vor_earliest_date="2026-03-01",
        vor_parse_ok=True,
    )
    assert dec.followup_status == "excluded_postprint"


def test_withdrawn_baseline_with_newer_public_sibling_is_included():
    dec = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[
            {"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z", "is_withdrawn": True},
            {"osf_id": "abc12_v2", "date_created": "2026-09-01T12:00:00Z", "is_withdrawn": False},
        ],
        crossref_check_ok=True,
        updated_preprint_parse_ok=True,
    )
    assert dec.followup_status == "updated_preprint"
    assert dec.selected_osf_id == "abc12_v2"


def test_whole_preprint_withdrawn_is_excluded():
    dec = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=True,
        osf_versions=[{"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z", "is_withdrawn": True}],
        crossref_check_ok=True,
    )
    assert dec.followup_status == "excluded_withdrawn"


def test_vor_published_after_cutoff_is_ignored_and_falls_back_to_eligible_osf_version():
    dec = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[
            {"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z"},
            {"osf_id": "abc12_v2", "date_created": "2027-03-07T23:00:00Z"},
            {"osf_id": "abc12_v3", "date_created": "2027-03-08T00:01:00Z"},  # after cutoff!
        ],
        crossref_check_ok=True,
        confirmed_vor_doi="10.1000/latevor",
        confirmed_vor_earliest_date="2027-03-08",  # after cutoff!
        updated_preprint_parse_ok=True,
    )
    assert dec.followup_status == "updated_preprint"
    assert dec.selected_osf_id == "abc12_v2"


def test_inaccessible_vor_stays_na_and_tracks_updated_preprint_fallback():
    dec = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[
            {"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z"},
            {"osf_id": "abc12_v2", "date_created": "2026-11-01T12:00:00Z"},
        ],
        crossref_check_ok=True,
        confirmed_vor_doi="10.1000/paywalled",
        confirmed_vor_earliest_date="2027-01-15",
        vor_parse_ok=False,
    )
    assert dec.followup_status == "vor_inaccessible"
    assert dec.fallback_preprint_osf_id == "abc12_v2"


def test_failed_checks_never_collapse_to_confirmed_unchanged():
    dec_osf_fail = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=False,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[],
        crossref_check_ok=True,
    )
    assert dec_osf_fail.followup_status == "metadata_check_failed"

    dec_cr_fail = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[{"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z"}],
        crossref_check_ok=False,
    )
    assert dec_cr_fail.followup_status == "metadata_check_failed"

    dec_parse_fail = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[
            {"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z"},
            {"osf_id": "abc12_v2", "date_created": "2026-10-01T12:00:00Z"},
        ],
        crossref_check_ok=True,
        updated_preprint_parse_ok=False,
    )
    assert dec_parse_fail.followup_status == "retrieval_or_parse_failed"


def test_confirmed_unchanged_and_drop_guards():
    dec = classify_followup_document(
        baseline_osf_id="abc12_v1",
        baseline_date_created="2026-04-10T12:00:00Z",
        baseline_file_sha256="sha1",
        assigned_at="",
        cutoff_utc=CUTOFF,
        osf_check_ok=True,
        osf_whole_preprint_withdrawn=False,
        osf_versions=[{"osf_id": "abc12_v1", "date_created": "2026-04-10T12:00:00Z", "file_sha256": "sha1"}],
        crossref_check_ok=True,
    )
    assert dec.followup_status == "confirmed_unchanged"

    assert bibliography_completeness_ok(baseline_ref_count=50, followup_ref_count=40) is True
    assert bibliography_completeness_ok(baseline_ref_count=50, followup_ref_count=10) is False

    hit, score, _ = find_fuzzy_citation_match(
        baseline_raw_citation="Soto, C. J. (2008). The developmental psychometrics of Big-Five self-reports.",
        baseline_title="The developmental psychometrics of Big-Five self-reports",
        followup_refs=[
            {"raw_citation": "Soto CJ et al (2008) Developmental psychometrics of Big-Five self-reports, JPSP"}
        ],
    )
    assert hit is True
    assert score >= 82.0


def _published(day, assigned="2026-05-07T07:55:44"):
    return classify_followup_document(
        baseline_osf_id="abc12_v1", baseline_date_created="2025-12-02T10:00:00Z", baseline_file_sha256="", assigned_at=assigned,
        cutoff_utc=CUTOFF, osf_check_ok=True, osf_whole_preprint_withdrawn=False,
        osf_versions=[{"osf_id": "abc12_v1", "date_created": "2025-12-02T10:00:00Z"}],
        crossref_check_ok=True, confirmed_vor_doi="10.1000/x", confirmed_vor_earliest_date=day, vor_parse_ok=True,
    ).followup_status


def test_papers_published_by_allocation_are_excluded():
    assert _published("2026-04-01") == "excluded_published_before_treatment"
    assert _published("2026-05-07") == "excluded_published_before_treatment"
    assert _published("2026-05-08") == "version_of_record"
    assert _published("2025-12-01") == "excluded_postprint"
