"""Decide which Crossref/OpenAlex records are worth showing a reviewer as a possible published version.

Pure functions: every raw candidate is cached, so these rules can be re-run offline. The protocol
(section 11.2) matches on title and author among publications after the preprint, and a person
verifies every match, so the rules aim for recall and only drop clear non-matches.
"""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence, Set

from rapidfuzz import fuzz

# Sources that identify the published version without relying on title similarity
DIRECT_SOURCES = {"osf_linked_doi", "openalex_same_work"}
NON_VOR_PREFIXES = ("10.31234/", "10.31235/", "10.31219/", "10.31222/", "10.35542/", "10.17605/",
                    "10.5281/", "10.2139/", "10.6084/", "10.1101/", "10.21203/", "10.20944/", "10.48550/")
VOR_TYPES = {"journal-article", "book-chapter", "proceedings-article"}


def _ascii(text: str) -> str:
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return text.lower().replace("ø", "o").replace("ß", "ss").replace("ł", "l")


def norm_title(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", _ascii(re.sub(r"<[^>]+>", " ", text or ""))).split())


def norm_surnames(names: Iterable[str]) -> Set[str]:
    """Comparable surnames: accents, case, hyphens and particles ("van den") ignored."""
    out: Set[str] = set()
    for name in names:
        parts = re.sub(r"[^\w\s]+", " ", _ascii(name or "")).split()
        parts = [p for p in parts if p not in {"jr", "sr", "ii", "iii"}]
        if parts:
            out.add(parts[-1])
    return out


def is_possible_vor_doi(doi: str) -> bool:
    d = (doi or "").lower()
    return bool(d) and "osf.io/" not in d and not d.startswith(NON_VOR_PREFIXES) and ".supp" not in d and "/supp" not in d


_NOT_AN_ARTICLE = re.compile(
    r"(author )?(response|reply|comment(ary)?) (of|to|on)\b|corrigendum|erratum|correction\b|retract|supplement|review of\b|peer review")


@dataclass(frozen=True)
class MatchEvidence:
    tier: str  # A = near-certain, B = plausible, "" = dropped
    title_similarity: float
    authors_shared: int
    author_overlap: float  # share of the shorter author list
    abstract_similarity: Optional[float]
    reason: str


def assess_candidate(
    *,
    source: str,
    preprint_titles: Sequence[str],
    preprint_authors: Sequence[str],
    preprint_abstract: str = "",
    first_version_date: Optional[dt.date] = None,
    cand_title: str = "",
    cand_authors: Sequence[str] = (),
    cand_abstract: str = "",
    cand_date: Optional[dt.date] = None,
) -> MatchEvidence:
    ct = norm_title(cand_title)
    titles = [t for t in (norm_title(x) for x in preprint_titles) if t]
    sort_sim = max((fuzz.token_sort_ratio(t, ct) for t in titles), default=0.0) if ct else 0.0
    # token_set is generous to short generic titles, so it only counts when lengths are comparable
    set_sim = max(
        (fuzz.token_set_ratio(t, ct) for t in titles if min(len(t), len(ct)) >= 0.45 * max(len(t), len(ct))),
        default=0.0,
    ) if ct else 0.0
    pa, ca = norm_surnames(preprint_authors), norm_surnames(cand_authors)
    shared = len(pa & ca)
    overlap = shared / min(len(pa), len(ca)) if pa and ca else 0.0
    abs_sim: Optional[float] = None
    if len(preprint_abstract) > 200 and len(cand_abstract) > 200:
        abs_sim = round(fuzz.token_sort_ratio(norm_title(preprint_abstract)[:2500], norm_title(cand_abstract)[:2500]), 1)

    def ev(tier: str, reason: str) -> MatchEvidence:
        return MatchEvidence(tier, round(sort_sim, 1), shared, round(overlap, 2), abs_sim, reason)

    authors_known = bool(pa and ca)
    strong_authors = overlap >= 0.5 and (shared >= 2 or min(len(pa), len(ca)) == 1)

    if source in DIRECT_SOURCES:
        sure = sort_sim >= 90 or (abs_sim or 0) >= 80 or (strong_authors and set_sim >= 60)
        return ev("A" if sure else "B", f"{source}")
    if _NOT_AN_ARTICLE.match(ct):
        return ev("", "correction, reply or review")
    if abs_sim is not None and abs_sim >= 80:
        return ev("A", "near-identical abstract")
    if authors_known and shared == 0:
        return ev("", "no shared author")
    distinctive = len(ct.split()) >= 5
    if cand_date and first_version_date and cand_date < first_version_date:
        # Earlier publications matter only as possible postprints, which keep their title
        if sort_sim >= 85 and (strong_authors or (not authors_known and distinctive)):
            return ev("B", "published before first preprint version: possible postprint")
        return ev("", "published before the preprint")
    if sort_sim >= 90:
        if strong_authors:
            return ev("A", "near-identical title and authors")
        return ev("B" if authors_known or distinctive else "", "near-identical title, authors unclear")
    if abs_sim is not None and abs_sim < 60 and sort_sim < 85:
        return ev("", "different abstract")
    if strong_authors and shared >= 2 and (sort_sim >= 65 or (set_sim >= 65 and overlap >= 0.8 and sort_sim >= 50)):
        return ev("B", "same authors, similar title")
    if shared and sort_sim >= 72:
        return ev("B", "shared author, similar title")
    return ev("", "weak title and author match")


def drop_redundant(rows: Sequence[dict]) -> list:
    """With a near-certain match for a preprint, weaker search hits are other papers by the same team."""
    if not any(r["tier"] == "A" for r in rows):
        return list(rows)
    return [r for r in rows if r["tier"] == "A" or any(d in r["candidate_source"] for d in DIRECT_SOURCES)]
