"""Pure baseline cohort, target-pair, deduplication, and self-replication logic."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from rapidfuzz import fuzz

from .common import (
    build_self_dois,
    normalize_doi,
    normalize_outcome_label,
    parse_iso_datetime,
    parse_osf_id,
)

_ANGLE_TAG_RE = re.compile(r"<[^>]+>")


def _strip_angle_tags(doi: str) -> str:
    """Match Wiley SICI DOIs whose ``<...>`` segment was stripped by plain-text email parsing."""
    return _ANGLE_TAG_RE.sub("", doi or "")


@dataclass
class TargetPair:
    osf_id: str
    original_doi: str
    replication_doi: str
    outcome_label: str
    ref_id: str
    citation_validation_status: str
    evidence_source: str
    in_sent_email: bool
    in_db_refs: bool
    is_self_replication: bool = False
    possible_self_title_match: bool = False


@dataclass
class PreprintBaselineResolution:
    pairs: List[TargetPair] = field(default_factory=list)
    evidence_source: str = "unverifiable_missing"
    payload_vs_db_diff: bool = False
    payload_diff_note: str = ""
    self_replication_detected: bool = False
    self_replication_only: bool = False
    possible_self_title_match: bool = False
    all_matches_rejected_validation: bool = False
    has_pending_validation_ref: bool = False
    reconstructed_note: str = ""


def select_primary_assigned_ids(assigned_rows: Sequence[Mapping[str, Any]], preprints_map: Mapping[str, Mapping[str, Any]]) -> Dict[str, str]:
    """Return ``{duplicate_osf_id: kept_osf_id}`` for any base_osf_id assigned more than once.

    Rule:
    1. Prefer the earliest assigned record that was actually emailed (if timestamps differ),
       matching the treat-once rule (§5.3).
    2. If assigned at the same time (or neither emailed), prefer the higher version number
       that is not excluded.
    """
    by_base: Dict[str, List[Mapping[str, Any]]] = {}
    for row in assigned_rows:
        pid = str(row.get("preprint_id") or "")
        base, _ = parse_osf_id(pid)
        if base:
            by_base.setdefault(base, []).append(row)

    dropped_to_kept: Dict[str, str] = {}
    for _base, rows in by_base.items():
        if len(rows) <= 1:
            continue

        def sort_key(row: Mapping[str, Any]) -> Tuple[int, str, int, int]:
            pid = str(row.get("preprint_id") or "")
            p = preprints_map.get(pid, {})
            _, ver = parse_osf_id(pid)
            assigned_ts = str(row.get("assigned_at") or "9999")
            # Primary preference: earliest assigned_at date (day precision) if emailed
            assigned_day = assigned_ts[:10]
            emailed = 0 if p.get("email_originals") else 1
            excluded = 1 if p.get("excluded") is True else 0
            # Higher version wins ties on the same day
            return (assigned_day, emailed, excluded, -(ver or 0))

        ordered = sorted(rows, key=sort_key)
        kept = str(ordered[0]["preprint_id"])
        for extra in ordered[1:]:
            dropped_to_kept[str(extra["preprint_id"])] = kept
    return dropped_to_kept


def _title_looks_like_self(preprint_title: str, rep_title: str) -> bool:
    pt = " ".join((preprint_title or "").lower().split())
    rt = " ".join((rep_title or "").lower().split())
    if len(pt) < 25 or len(rt) < 25:
        return False
    return fuzz.token_set_ratio(pt, rt) >= 92.0 and fuzz.ratio(pt, rt) >= 85.0


def resolve_baseline_targets(
    *,
    osf_id: str,
    arm: str,
    preprint: Mapping[str, Any],
    refs: Sequence[Mapping[str, Any]],
    flora_lookup: Mapping[Tuple[str, str], Mapping[str, str]],
    flora_by_orig: Mapping[str, Sequence[Mapping[str, str]]],
    flora_unfiltered_by_orig: Optional[Mapping[str, Sequence[Mapping[str, str]]]] = None,
    flora_filter_log: Optional[Mapping[str, Sequence[Mapping[str, str]]]] = None,
) -> PreprintBaselineResolution:
    """Resolve frozen baseline target pairs for one assigned preprint.

    Decision #3: For archive-verified sent treatment preprints, ``email_originals`` is
    authoritative (enriched with outcome labels from DB/FLoRA CSV). For control and
    unsent treatment preprints, DB ``flora_ref_pairs`` (with ``flora_replication_cited
    == False``) is used, with symmetric validation/self-replication checks.
    """
    res = PreprintBaselineResolution()
    self_dois = build_self_dois(preprint)
    preprint_title = str(preprint.get("title") or "")

    # Index DB references by normalized DOI (plus angle-tag-stripped key for Wiley SICI DOIs)
    refs_by_doi: Dict[str, List[Mapping[str, Any]]] = {}
    canonical_doi_by_stripped: Dict[str, str] = {}
    all_cited_dois: Set[str] = set()
    for r in refs:
        d = normalize_doi(r.get("doi"))
        if d:
            all_cited_dois.add(d)
            refs_by_doi.setdefault(d, []).append(r)
            stripped = _strip_angle_tags(d)
            if stripped and stripped != d:
                canonical_doi_by_stripped[stripped] = d

    # Also allow resolving angle-stripped DOIs against FLoRA CSV keys
    for fd in flora_by_orig.keys():
        stripped = _strip_angle_tags(fd)
        if stripped and stripped != fd and stripped not in canonical_doi_by_stripped:
            canonical_doi_by_stripped[stripped] = fd

    # Collect DB flora_ref_pairs (including rejected / cited for diagnostics)
    db_eligible_pairs: Dict[Tuple[str, str], TargetPair] = {}
    db_rejected_origs: Set[str] = set()
    db_any_flora_origs: Set[str] = set()
    db_self_hits: Set[Tuple[str, str]] = set()
    db_pair_meta: Dict[Tuple[str, str], Mapping[str, Any]] = {}

    for r in refs:
        doi_o = normalize_doi(r.get("doi"))
        val_status = str(r.get("citation_validation_status") or "").strip().lower()
        if val_status == "pending_review":
            res.has_pending_validation_ref = True
        pairs = r.get("flora_ref_pairs") or []
        if not doi_o or not pairs:
            continue
        db_any_flora_origs.add(doi_o)
        if val_status == "rejected":
            db_rejected_origs.add(doi_o)
            continue
        if r.get("flora_replication_cited") is True:
            continue
        ref_id = str(r.get("ref_id") or "")
        for p in pairs:
            if not isinstance(p, Mapping):
                continue
            doi_r = normalize_doi(p.get("doi_r") or p.get("doi"))
            if not doi_r:
                continue
            db_pair_meta[(doi_o, doi_r)] = p
            is_self = doi_r in self_dois
            csv_meta = flora_lookup.get((doi_o, doi_r), {})
            rep_title = str(p.get("title_r") or csv_meta.get("title_r") or "")
            possible_self = (not is_self) and _title_looks_like_self(preprint_title, rep_title)
            if is_self:
                db_self_hits.add((doi_o, doi_r))
                continue
            if possible_self:
                res.possible_self_title_match = True
            outcome = normalize_outcome_label(
                p.get("replication_outcome") or p.get("outcome") or csv_meta.get("outcome")
            )
            db_eligible_pairs[(doi_o, doi_r)] = TargetPair(
                osf_id=osf_id,
                original_doi=doi_o,
                replication_doi=doi_r,
                outcome_label=outcome,
                ref_id=ref_id,
                citation_validation_status=val_status or "unknown",
                evidence_source="db_flora_refs",
                in_sent_email=False,
                in_db_refs=True,
                is_self_replication=False,
                possible_self_title_match=possible_self,
            )

    # Check sent email_originals (authoritative for archive-verified treatment sends)
    email_originals = preprint.get("email_originals") or []
    if email_originals:
        email_pairs: Dict[Tuple[str, str], TargetPair] = {}
        email_self_hits: Set[Tuple[str, str]] = set()
        email_all_origs: Set[str] = set()
        email_rejected_origs: Set[str] = set()

        for orig in email_originals:
            if not isinstance(orig, Mapping):
                continue
            raw_doi_o = normalize_doi(orig.get("doi"))
            if not raw_doi_o:
                continue
            # Restore angle-bracketed SICI DOI if stripped during email plain-text parsing
            doi_o = canonical_doi_by_stripped.get(raw_doi_o, raw_doi_o)
            email_all_origs.add(doi_o)
            matching_refs = refs_by_doi.get(doi_o, [])
            ref_id = str(matching_refs[0].get("ref_id") or "") if matching_refs else ""
            val_statuses = {
                str(mr.get("citation_validation_status") or "").strip().lower()
                for mr in matching_refs
            }
            if val_statuses and val_statuses == {"rejected"}:
                email_rejected_origs.add(doi_o)
                continue
            val_status = next((v for v in sorted(val_statuses) if v), "unknown")

            for rep in orig.get("replications") or []:
                if not isinstance(rep, Mapping):
                    continue
                raw_doi_r = normalize_doi(rep.get("doi") or rep.get("doi_r"))
                if not raw_doi_r:
                    continue
                doi_r = canonical_doi_by_stripped.get(raw_doi_r, raw_doi_r)
                is_self = doi_r in self_dois
                db_meta = db_pair_meta.get((doi_o, doi_r), {})
                csv_meta = flora_lookup.get((doi_o, doi_r), {})
                rep_title = str(
                    rep.get("title_r") or db_meta.get("title_r") or csv_meta.get("title_r") or ""
                )
                possible_self = (not is_self) and _title_looks_like_self(preprint_title, rep_title)
                if is_self:
                    email_self_hits.add((doi_o, doi_r))
                    continue
                if possible_self:
                    res.possible_self_title_match = True
                outcome = normalize_outcome_label(
                    rep.get("replication_outcome")
                    or rep.get("outcome")
                    or db_meta.get("replication_outcome")
                    or db_meta.get("outcome")
                    or csv_meta.get("outcome")
                )
                in_db = (doi_o, doi_r) in db_eligible_pairs
                email_pairs[(doi_o, doi_r)] = TargetPair(
                    osf_id=osf_id,
                    original_doi=doi_o,
                    replication_doi=doi_r,
                    outcome_label=outcome,
                    ref_id=ref_id,
                    citation_validation_status=val_status,
                    evidence_source="email_originals",
                    in_sent_email=True,
                    in_db_refs=in_db,
                    is_self_replication=False,
                    possible_self_title_match=possible_self,
                )

        # Fallback if email_originals archive parser failed to split Replication line (e.g. dkfqw_v2)
        if not email_pairs and not email_self_hits and not (email_all_origs and email_all_origs == email_rejected_origs) and db_eligible_pairs:
            res.pairs = sorted(db_eligible_pairs.values(), key=lambda x: (x.original_doi, x.replication_doi))
            res.evidence_source = "db_flora_refs_email_parse_fallback"
            res.reconstructed_note = "email_originals had empty replications list (archive parse glitch); recovered exact pair from DB flora_ref_pairs"
            return res

        res.self_replication_detected = bool(email_self_hits or db_self_hits)
        if email_all_origs and email_all_origs == email_rejected_origs:
            res.all_matches_rejected_validation = True
        if not email_pairs and email_self_hits:
            res.self_replication_only = True

        # Compare emailed originals against DB eligible originals
        emailed_non_rejected_origs = {k[0] for k in email_pairs}
        db_origs = {k[0] for k in db_eligible_pairs}
        if emailed_non_rejected_origs != db_origs:
            res.payload_vs_db_diff = True
            only_email = sorted(emailed_non_rejected_origs - db_origs)
            only_db = sorted(db_origs - emailed_non_rejected_origs)
            res.payload_diff_note = f"only_in_email={only_email}; only_in_db={only_db}"

        res.pairs = sorted(email_pairs.values(), key=lambda x: (x.original_doi, x.replication_doi))
        res.evidence_source = "email_originals" if res.pairs else (
            "rejected_post_validation"
            if res.all_matches_rejected_validation
            else "self_replication_only"
            if res.self_replication_only
            else "email_originals_empty"
        )
        return res

    # Non-emailed (control or unsent treatment) path
    res.self_replication_detected = bool(db_self_hits)
    if db_any_flora_origs and db_any_flora_origs == db_rejected_origs:
        res.all_matches_rejected_validation = True

    if db_eligible_pairs:
        res.pairs = sorted(db_eligible_pairs.values(), key=lambda x: (x.original_doi, x.replication_doi))
        res.evidence_source = "db_flora_refs"
        return res

    if db_self_hits:
        res.self_replication_only = True
        res.evidence_source = "self_replication_only"
        return res

    if res.all_matches_rejected_validation:
        res.evidence_source = "rejected_post_validation"
        return res

    # Fallback diagnostics for records whose DB flora_ref_pairs were cleared or marked rep_cited=True
    reconstructed: Dict[Tuple[str, str], TargetPair] = {}
    notes: List[str] = []

    # Check if refs match the Sep 17 filtered FLoRA CSV without a cited replication
    for doi_o, rlist in refs_by_doi.items():
        candidates = flora_by_orig.get(doi_o) or []
        if not candidates:
            continue
        non_self = [c for c in candidates if c["doi_r"] not in self_dois]
        if not non_self:
            res.self_replication_detected = True
            continue
        already_cited = any(c["doi_r"] in all_cited_dois for c in non_self)
        if already_cited:
            notes.append(f"{doi_o}: replication currently cited in baseline refs")
            continue
        ref_id = str(rlist[0].get("ref_id") or "")
        for c in non_self:
            reconstructed[(doi_o, c["doi_r"])] = TargetPair(
                osf_id=osf_id,
                original_doi=doi_o,
                replication_doi=c["doi_r"],
                outcome_label=normalize_outcome_label(c.get("outcome")),
                ref_id=ref_id,
                citation_validation_status="reconstructed",
                evidence_source="reconstructed_flora_csv",
                in_sent_email=False,
                in_db_refs=False,
            )

    if reconstructed:
        res.pairs = sorted(reconstructed.values(), key=lambda x: (x.original_doi, x.replication_doi))
        res.evidence_source = "reconstructed_flora_csv"
        res.reconstructed_note = "; ".join(notes)
        return res

    # Explain why no current filtered FLoRA match exists
    if flora_unfiltered_by_orig:
        unfilt_hits = sorted(d for d in refs_by_doi if d in flora_unfiltered_by_orig)
        if unfilt_hits:
            notes.append(f"in_unfiltered_flora={unfilt_hits[:5]}")
    if flora_filter_log:
        flog_hits = sorted(d for d in refs_by_doi if d in flora_filter_log)
        if flog_hits:
            reasons = {
                entry.get("reason", "")
                for d in flog_hits
                for entry in flora_filter_log.get(d, [])
            }
            notes.append(f"in_filter_log={flog_hits[:5]} reasons={sorted(reasons)}")

    # Check if DB still had flora_ref_pairs with rep_cited=True
    cited_flora_origs = sorted(
        normalize_doi(r.get("doi"))
        for r in refs
        if r.get("flora_ref_pairs") and r.get("flora_replication_cited") is True
    )
    if cited_flora_origs:
        notes.append(f"db_rep_already_cited={cited_flora_origs}")

    res.reconstructed_note = "; ".join(notes) if notes else "no match in current DB or Sep 17 FLoRA CSV"
    res.evidence_source = "unverifiable_missing"
    return res


def determine_baseline_exclusion(
    *,
    osf_id: str,
    preprint: Mapping[str, Any],
    resolution: PreprintBaselineResolution,
    duplicate_kept_id: Optional[str],
) -> Tuple[bool, str]:
    """Return ``(is_excluded, reason)`` for symmetric baseline/post-allocation exclusions.

    Only symmetric, outcome-blind post-allocation exclusions apply here:
    - duplicate_base_osf_id
    - non_real_match_post_validation (Issue #70)
    - self_replication_only (Issue #69)
    - unverifiable_historical_flora_assignment (no recoverable target pair)

    Operational non-delivery (manual_review_hold, queue pending) and pre-allocation
    readmitted exclusions (where ``preprint.excluded`` is not True) stay INCLUDED.
    """
    if duplicate_kept_id:
        return True, "duplicate_base_osf_id"

    p_excl = preprint.get("excluded") is True
    p_reason = str(preprint.get("excluded_reason") or "").strip()

    if p_excl and p_reason == "non_real_match_post_validation":
        return True, "non_real_match_post_validation"
    if resolution.all_matches_rejected_validation:
        return True, "non_real_match_post_validation"

    if p_excl and p_reason == "self_replication_email_deviation":
        return True, "self_replication_only"
    if resolution.self_replication_only:
        return True, "self_replication_only"

    if p_excl and p_reason == "unverifiable_historical_flora_assignment":
        return True, "unverifiable_historical_flora_assignment"
    if not resolution.pairs:
        return True, "unverifiable_historical_flora_assignment"

    return False, ""
