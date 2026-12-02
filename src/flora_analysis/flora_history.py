"""Helpers for loading FLoRA CSV snapshots to enrich outcome labels and audit drift."""
from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .common import normalize_doi, normalize_outcome_label


def load_flora_csv(csv_path: Path) -> Dict[str, List[Dict[str, str]]]:
    """Load a filtered/unfiltered FLoRA CSV keyed by normalized original DOI."""
    pairs_by_orig: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    if not csv_path.exists():
        return {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            doi_o = normalize_doi(row.get("doi_o"))
            doi_r = normalize_doi(row.get("doi_r"))
            if not doi_o or not doi_r:
                continue
            outcome = normalize_outcome_label(row.get("outcome"))
            pairs_by_orig[doi_o].append(
                {
                    "doi_o": doi_o,
                    "doi_r": doi_r,
                    "outcome": outcome,
                    "title_r": str(row.get("title_r") or "").strip(),
                    "title_o": str(row.get("title_o") or "").strip(),
                    "apa_ref_r": str(row.get("apa_ref_r") or "").strip(),
                    "apa_ref_o": str(row.get("apa_ref_o") or "").strip(),
                }
            )
    return dict(pairs_by_orig)


def load_flora_filter_log(log_path: Path) -> Dict[str, List[Dict[str, str]]]:
    """Load FLoRA filter log entries (pairs removed during filtering) by original DOI."""
    by_orig: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    if not log_path.exists():
        return {}
    with log_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            doi_o = normalize_doi(row.get("doi_o"))
            if not doi_o:
                continue
            by_orig[doi_o].append(
                {
                    "doi_o": doi_o,
                    "doi_r": normalize_doi(row.get("doi_r")),
                    "reason": str(row.get("reason") or "").strip(),
                    "detail": str(row.get("detail") or "").strip(),
                }
            )
    return dict(by_orig)


def build_pair_outcome_lookup(
    flora_by_orig: Dict[str, List[Dict[str, str]]],
) -> Dict[Tuple[str, str], Dict[str, str]]:
    """Index ``(doi_o, doi_r)`` -> FLoRA metadata row for fast label/title enrichment."""
    lookup: Dict[Tuple[str, str], Dict[str, str]] = {}
    for doi_o, rows in flora_by_orig.items():
        for r in rows:
            key = (doi_o, r["doi_r"])
            if key not in lookup or (not lookup[key].get("outcome") and r.get("outcome")):
                lookup[key] = r
    return lookup
