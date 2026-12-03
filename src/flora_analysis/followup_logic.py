"""Pure follow-up version selection, postprint/withdrawal rules, and drop-screening logic."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Set, Tuple

from rapidfuzz import fuzz

from .common import normalize_doi, parse_iso_datetime, parse_osf_id


VALID_FOLLOWUP_STATUSES = {
    "version_of_record",
    "updated_preprint",
    "confirmed_unchanged",
    "vor_inaccessible",
    "retrieval_or_parse_failed",
    "metadata_check_failed",
    "excluded_postprint",
    "excluded_published_before_treatment",
    "excluded_withdrawn",
}


@dataclass(frozen=True)
class FollowupDecision:
    followup_status: str
    selected_source: str  # "vor", "osf_updated", "baseline_unchanged", "none"
    selected_osf_id: str
    selected_doi: str
    selected_public_date: str
    selection_reason: str
    fallback_preprint_osf_id: str = ""
    fallback_preprint_date: str = ""


def select_latest_eligible_osf_version(
    *,
    baseline_osf_id: str,
    versions: Sequence[Mapping[str, Any]],
    cutoff_utc: dt.datetime,
) -> Tuple[Optional[Mapping[str, Any]], bool, bool]:
    """Select the latest non-withdrawn public OSF version created on or before ``cutoff_utc``.

    Returns ``(selected_version, all_versions_withdrawn, baseline_only_withdrawn)``.
    Implements Decision 5b: if the baseline version is withdrawn but a valid public
    sibling version exists on or before cutoff, return that public sibling.
    """
    if not versions:
        return None, False, False

    eligible: list[tuple[dt.datetime, int, Mapping[str, Any]]] = []
    any_non_withdrawn = False
    baseline_withdrawn = False

    for v in versions:
        vid = str(v.get("osf_id") or "")
        is_withdrawn = bool(v.get("is_withdrawn")) or bool(v.get("date_withdrawn"))
        is_public = v.get("is_published", True) is not False and str(v.get("reviews_state") or "").lower() != "rejected"
        created = parse_iso_datetime(v.get("date_created"))

        if vid.lower() == baseline_osf_id.lower() and is_withdrawn:
            baseline_withdrawn = True

        if not is_withdrawn and is_public:
            any_non_withdrawn = True
            if created is not None and created <= cutoff_utc:
                _, ver_num = parse_osf_id(vid)
                eligible.append((created, ver_num or 0, v))

    if not any_non_withdrawn:
        return None, True, baseline_withdrawn

    if not eligible:
        return None, False, baseline_withdrawn

    eligible.sort(key=lambda item: (item[0], item[1]))
    return eligible[-1][2], False, baseline_withdrawn


def classify_followup_document(
    *,
    baseline_osf_id: str,
    baseline_date_created: str,
    baseline_file_sha256: str,
    assigned_at: str,
    cutoff_utc: dt.datetime,
    osf_check_ok: bool,
    osf_whole_preprint_withdrawn: bool,
    osf_versions: Sequence[Mapping[str, Any]],
    crossref_check_ok: bool,
    confirmed_vor_doi: str = "",
    confirmed_vor_earliest_date: str = "",
    vor_parse_ok: Optional[bool] = None,
    updated_preprint_parse_ok: Optional[bool] = None,
) -> FollowupDecision:
    """Apply the protocol + locked-decision hierarchy to choose the follow-up status.

    Never allows a failed metadata check, download error, or GROBID parse failure
    to silently collapse into ``confirmed_unchanged``.
    """
    baseline_dt = parse_iso_datetime(baseline_date_created)
    baseline_day = baseline_dt.date() if baseline_dt else None
    cutoff_day = cutoff_utc.date()
    assigned_dt = parse_iso_datetime(assigned_at)

    # 1. Check confirmed Version of Record chronology (Decision 5a: earliest public/online date)
    vor_doi = normalize_doi(confirmed_vor_doi)
    vor_dt = parse_iso_datetime(confirmed_vor_earliest_date)
    vor_day = vor_dt.date() if vor_dt else None

    if vor_doi and vor_day is not None:
        if baseline_day is not None and vor_day < baseline_day:
            return FollowupDecision(
                followup_status="excluded_postprint",
                selected_source="none",
                selected_osf_id="",
                selected_doi=vor_doi,
                selected_public_date=vor_day.isoformat(),
                selection_reason=(
                    f"VoR earliest public date ({vor_day.isoformat()}) precedes baseline OSF "
                    f"creation date ({baseline_day.isoformat()})"
                ),
            )

        # Published by the time of allocation: the reference list could no longer change (criterion 3 of §5.1).
        # Allocation is used because it exists in both arms; emails followed within days.
        if assigned_dt is not None and vor_day <= assigned_dt.date():
            return FollowupDecision(
                followup_status="excluded_published_before_treatment",
                selected_source="none",
                selected_osf_id="",
                selected_doi=vor_doi,
                selected_public_date=vor_day.isoformat(),
                selection_reason=f"VoR public on {vor_day.isoformat()}, allocation on {assigned_dt.date().isoformat()}",
            )

    # 2. Check OSF version history and withdrawal status (Decision 5b)
    if not osf_check_ok:
        # Even if OSF failed, a confirmed eligible VoR that parsed cleanly can still resolve
        if not (vor_doi and vor_day is not None and vor_day <= cutoff_day):
            return FollowupDecision(
                followup_status="metadata_check_failed",
                selected_source="none",
                selected_osf_id="",
                selected_doi="",
                selected_public_date="",
                selection_reason="OSF metadata check failed; cannot confirm unchanged or withdrawn",
            )

    latest_osf, all_withdrawn, baseline_only_withdrawn = select_latest_eligible_osf_version(
        baseline_osf_id=baseline_osf_id,
        versions=osf_versions,
        cutoff_utc=cutoff_utc,
    )

    if (osf_whole_preprint_withdrawn or all_withdrawn) and not (vor_doi and vor_day is not None and vor_day <= cutoff_day):
        return FollowupDecision(
            followup_status="excluded_withdrawn",
            selected_source="none",
            selected_osf_id="",
            selected_doi="",
            selected_public_date="",
            selection_reason="Confirmed withdrawal/removal of preprint on OSF with no eligible public sibling",
        )

    # Identify whether an updated OSF preprint version exists on or before cutoff
    has_updated_osf = False
    updated_osf_id = ""
    updated_osf_date = ""
    if latest_osf is not None:
        latest_id = str(latest_osf.get("osf_id") or "")
        latest_sha = str(latest_osf.get("file_sha256") or "")
        _, base_ver = parse_osf_id(baseline_osf_id)
        _, latest_ver = parse_osf_id(latest_id)
        version_advanced = (latest_id.lower() != baseline_osf_id.lower()) and (
            (latest_ver or 0) > (base_ver or 0) or baseline_only_withdrawn
        )
        file_changed = bool(baseline_file_sha256 and latest_sha and latest_sha != baseline_file_sha256)
        if version_advanced or file_changed:
            has_updated_osf = True
            updated_osf_id = latest_id
            updated_osf_date = str(latest_osf.get("date_created") or "")

    # 3. Confirmed eligible Version of Record (<= cutoff_utc) takes priority (§11.2)
    if vor_doi and vor_day is not None and vor_day <= cutoff_day:
        if vor_parse_ok is True:
            return FollowupDecision(
                followup_status="version_of_record",
                selected_source="vor",
                selected_osf_id=updated_osf_id,
                selected_doi=vor_doi,
                selected_public_date=vor_day.isoformat(),
                selection_reason="Confirmed Version of Record published on or before cutoff",
                fallback_preprint_osf_id=updated_osf_id if has_updated_osf else "",
                fallback_preprint_date=updated_osf_date if has_updated_osf else "",
            )
        # Decision 6a: verified VoR that is inaccessible/unparseable -> NA in primary,
        # recording any updated OSF preprint for sensitivity analysis.
        return FollowupDecision(
            followup_status="vor_inaccessible",
            selected_source="none",
            selected_osf_id="",
            selected_doi=vor_doi,
            selected_public_date=vor_day.isoformat(),
            selection_reason="Confirmed VoR on or before cutoff but full-text/references inaccessible or failed parse",
            fallback_preprint_osf_id=updated_osf_id if has_updated_osf else "",
            fallback_preprint_date=updated_osf_date if has_updated_osf else "",
        )

    # 4. Require Crossref check to have succeeded before declaring no VoR exists
    if not crossref_check_ok:
        return FollowupDecision(
            followup_status="metadata_check_failed",
            selected_source="none",
            selected_osf_id=updated_osf_id,
            selected_doi="",
            selected_public_date=updated_osf_date,
            selection_reason="Crossref VoR check failed; cannot confirm absence of published version",
        )

    # 5. No eligible VoR -> use latest updated OSF preprint if one exists
    if has_updated_osf:
        if updated_preprint_parse_ok is True:
            return FollowupDecision(
                followup_status="updated_preprint",
                selected_source="osf_updated",
                selected_osf_id=updated_osf_id,
                selected_doi="",
                selected_public_date=updated_osf_date,
                selection_reason="No eligible VoR; using latest public OSF version on or before cutoff",
            )
        return FollowupDecision(
            followup_status="retrieval_or_parse_failed",
            selected_source="none",
            selected_osf_id=updated_osf_id,
            selected_doi="",
            selected_public_date=updated_osf_date,
            selection_reason="Updated OSF preprint found on or before cutoff, but download/GROBID parse failed",
        )

    # 6. Confirmed unchanged: OSF check ok, Crossref check ok, no eligible VoR, no newer OSF version
    if latest_osf is None:
        return FollowupDecision(
            followup_status="metadata_check_failed",
            selected_source="none",
            selected_osf_id="",
            selected_doi="",
            selected_public_date="",
            selection_reason="No eligible OSF version returned despite non-withdrawn status",
        )

    return FollowupDecision(
        followup_status="confirmed_unchanged",
        selected_source="baseline_unchanged",
        selected_osf_id=baseline_osf_id,
        selected_doi="",
        selected_public_date=str(latest_osf.get("date_created") or baseline_date_created),
        selection_reason="Confirmed no eligible VoR and no updated OSF version on or before cutoff",
    )


def bibliography_completeness_ok(
    *,
    baseline_ref_count: int,
    followup_ref_count: int,
    min_absolute_refs: int = 3,
    min_ratio_of_baseline: float = 0.5,
) -> bool:
    """Guard against truncated parses causing spurious 'original dropped' outcomes."""
    if followup_ref_count < min_absolute_refs:
        return False
    if baseline_ref_count > 0 and followup_ref_count < int(baseline_ref_count * min_ratio_of_baseline):
        return False
    return True


def find_fuzzy_citation_match(
    *,
    baseline_raw_citation: str,
    baseline_title: str,
    followup_refs: Sequence[Mapping[str, Any]],
    threshold: float = 82.0,
) -> Tuple[bool, float, str]:
    """Check whether an apparently dropped original still appears in unresolved follow-up strings."""
    probe = " ".join((baseline_title or baseline_raw_citation or "").lower().split())
    if len(probe) < 15:
        return False, 0.0, ""
    best_score = 0.0
    best_ref = ""
    for r in followup_refs:
        cand = " ".join(str(r.get("raw_citation") or r.get("title") or "").lower().split())
        if len(cand) < 15:
            continue
        score = float(fuzz.token_set_ratio(probe, cand))
        if score > best_score:
            best_score = score
            best_ref = str(r.get("raw_citation") or r.get("title") or "")[:200]
    return best_score >= threshold, round(best_score, 1), best_ref
