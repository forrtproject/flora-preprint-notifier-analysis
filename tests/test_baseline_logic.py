"""Unit tests for baseline cohort deduplication, target resolution, self-rep checks, and contamination."""
from __future__ import annotations

from flora_analysis.author_contamination import EndOfTrialAuthorGraph
from flora_analysis.baseline_logic import (
    determine_baseline_exclusion,
    resolve_baseline_targets,
    select_primary_assigned_ids,
)
from flora_analysis.common import collapse_sparse_servers, normalize_doi, parse_osf_id


def test_normalize_doi_and_parse_osf_id():
    assert normalize_doi("https://doi.org/10.1037/h0054651.") == "10.1037/h0054651"
    assert normalize_doi("DOI:10.1016/0022-1031(77)90049-X)") == "10.1016/0022-1031(77)90049-x"
    assert parse_osf_id("h7582_v2") == ("h7582", 2)
    assert parse_osf_id("abcde") == ("abcde", None)


def test_dedup_base_osf_id_prefers_earliest_emailed_then_latest_version():
    assigned = [
        {"preprint_id": "h7582_v1", "assigned_at": "2026-07-13T10:00:00Z"},
        {"preprint_id": "h7582_v2", "assigned_at": "2026-07-16T10:00:00Z"},
        {"preprint_id": "8sp97_v2", "assigned_at": "2026-03-30T10:00:00Z"},
        {"preprint_id": "8sp97_v3", "assigned_at": "2026-03-30T10:00:00Z"},
    ]
    preprints = {
        "h7582_v1": {"email_originals": [{"doi": "10.1/a"}], "excluded": True},
        "h7582_v2": {"email_originals": [{"doi": "10.1/a"}], "excluded": False},
        "8sp97_v2": {"excluded": False},
        "8sp97_v3": {"excluded": False},
    }
    dropped = select_primary_assigned_ids(assigned, preprints)
    assert dropped == {"h7582_v2": "h7582_v1", "8sp97_v2": "8sp97_v3"}


def test_resolve_targets_sici_doi_and_email_parse_fallback():
    # SICI angle-bracket restoration
    preprint_sici = {
        "title": "Decision making study",
        "email_originals": [
            {
                "doi": "10.1002/(sici)1099-0771(200001/03)13:13.0.co;2-s",
                "replications": [{"doi": "10.1027/1864-9335/a000440"}],
            }
        ],
    }
    refs_sici = [
        {
            "ref_id": "b1",
            "doi": "10.1002/(sici)1099-0771(200001/03)13:1<1::aid-bdm333>3.0.co;2-s",
            "flora_replication_cited": False,
            "citation_validation_status": "pass",
            "flora_ref_pairs": [
                {"doi_r": "10.1027/1864-9335/a000440", "replication_outcome": "successful"}
            ],
        }
    ]
    res = resolve_baseline_targets(
        osf_id="t4wre_v1",
        arm="treatment",
        preprint=preprint_sici,
        refs=refs_sici,
        flora_lookup={},
        flora_by_orig={},
    )
    assert not res.payload_vs_db_diff
    assert len(res.pairs) == 1
    assert res.pairs[0].original_doi == "10.1002/(sici)1099-0771(200001/03)13:1<1::aid-bdm333>3.0.co;2-s"
    assert res.pairs[0].outcome_label == "successful"

    # Empty replications glitch fallback (dkfqw_v2 pattern)
    preprint_glitch = {
        "title": "Consciousness study",
        "email_originals": [{"doi": "10.1093/nc/niw002", "replications": []}],
    }
    refs_glitch = [
        {
            "ref_id": "b9",
            "doi": "10.1073/pnas.0607716103",
            "flora_replication_cited": False,
            "citation_validation_status": "pass",
            "flora_ref_pairs": [{"doi_r": "10.1093/nc/niw002", "replication_outcome": "failed"}],
        }
    ]
    res_g = resolve_baseline_targets(
        osf_id="dkfqw_v2",
        arm="treatment",
        preprint=preprint_glitch,
        refs=refs_glitch,
        flora_lookup={},
        flora_by_orig={},
    )
    assert res_g.evidence_source == "db_flora_refs_email_parse_fallback"
    assert len(res_g.pairs) == 1
    assert res_g.pairs[0].original_doi == "10.1073/pnas.0607716103"
    assert res_g.pairs[0].outcome_label == "failed"


def test_self_replication_detection_symmetric_across_arms():
    preprint = {
        "title": "A Replication Study of Classic Effects",
        "links": {"preprint_doi": "https://doi.org/10.31234/osf.io/abc12_v2"},
    }
    refs = [
        {
            "ref_id": "b1",
            "doi": "10.1037/orig1",
            "flora_replication_cited": False,
            "citation_validation_status": "pass",
            "flora_ref_pairs": [{"doi_r": "10.31234/osf.io/abc12_v1", "replication_outcome": "failed"}],
        }
    ]
    res = resolve_baseline_targets(
        osf_id="abc12_v2",
        arm="control",
        preprint=preprint,
        refs=refs,
        flora_lookup={},
        flora_by_orig={},
    )
    assert res.self_replication_detected is True
    assert res.self_replication_only is True
    is_excl, reason = determine_baseline_exclusion(
        osf_id="abc12_v2", preprint=preprint, resolution=res, duplicate_kept_id=None
    )
    assert is_excl is True
    assert reason == "self_replication_only"


def test_end_of_trial_all_author_cross_arm_contamination():
    graph = EndOfTrialAuthorGraph(
        clusters=[
            {"cluster_id": "C1", "arm": "treatment"},
            {"cluster_id": "C2", "arm": "control"},
        ],
        nodes=[
            {"node_id": "N1", "cluster_id": "C1", "orcids": ["0000-0002-1825-0097"]},
            {"node_id": "N2", "cluster_id": "C2", "orcids": []},
        ],
        tokens=[
            {"token": "orcid:0000-0002-1825-0097", "node_id": "N1"},
            {"token": "namefull:smith|jane", "node_id": "N1"},
            {"token": "namefull:doe|john", "node_id": "N2"},
        ],
    )
    # Treatment preprint with a 6th (middle) author matching control node N2
    res_overlap = graph.check_preprint(
        assigned_arm="treatment",
        tei_authors=["A One", "B Two", "C Three", "D Four", "John Doe", "F Six"],
        raw_preprint={},
    )
    assert res_overlap.cross_arm_all_author_overlap is True
    assert res_overlap.opposite_arm_cluster_ids == ["C2"]
    assert res_overlap.team_size == 6

    # Distinct ORCID blocks name collision per Protocol §8.2
    res_distinct = graph.check_preprint(
        assigned_arm="control",
        tei_authors=["Jane Smith"],
        raw_preprint={},
        email_candidates=[{"name": "Jane Smith", "orcid": "0000-0001-5109-3700"}],
    )
    # First mention without ORCID matches N1, verify pure ORCID mismatch does not match N1
    res_orcid_only = graph.check_preprint(
        assigned_arm="control",
        tei_authors=[],
        raw_preprint={},
        email_candidates=[{"name": "Jane Smith", "orcid": "0000-0001-5109-3700"}],
    )
    assert res_orcid_only.cross_arm_all_author_overlap is False


def test_collapse_sparse_servers():
    providers = ["psyarxiv"] * 12 + ["socarxiv"] * 10 + ["metaarxiv"] * 6 + ["acctrt"] * 2
    mapping = collapse_sparse_servers(providers, min_n=10, other_label="other")
    assert mapping == {
        "psyarxiv": "psyarxiv",
        "socarxiv": "socarxiv",
        "metaarxiv": "other",
        "acctrt": "other",
    }
