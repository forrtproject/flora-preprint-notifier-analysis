"""Shared normalization, identifier, and date helpers for FLoRA-Notify analysis."""
from __future__ import annotations

import datetime as dt
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Set, Tuple
from urllib.parse import unquote

_OSF_VERSION_RE = re.compile(r"^(?P<base>[a-z0-9]+)(?:_v(?P<ver>\d+))?$", re.IGNORECASE)
_OSF_DOI_RE = re.compile(
    r"^(?P<prefix>10\.\d+/osf\.io/)(?P<id>[a-z0-9]+(?:_v\d+)?)$",
    re.IGNORECASE,
)


def load_analysis_config(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def normalize_doi(value: Any) -> str:
    """Normalize a DOI string (strip URL/prefix, lowercase, trim trailing noise)."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.upper() == "NA":
        return ""
    text = unquote(text).strip().lower()
    for prefix in (
        "https://doi.org/",
        "http://doi.org/",
        "https://dx.doi.org/",
        "http://dx.doi.org/",
        "doi:",
    ):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    text = text.rstrip(".,; ")
    while text.endswith(")") and text.count(")") > text.count("("):
        text = text[:-1].rstrip(".,; ")
    return text


def parse_osf_id(osf_id: Any) -> Tuple[str, Optional[int]]:
    """Split an OSF preprint ID into (base_osf_id, version_number_or_None)."""
    raw = str(osf_id or "").strip().lower()
    if not raw:
        return "", None
    match = _OSF_VERSION_RE.match(raw)
    if not match:
        if "_v" in raw:
            base, _, tail = raw.rpartition("_v")
            return base, int(tail) if tail.isdigit() else None
        return raw, None
    ver = match.group("ver")
    return match.group("base"), int(ver) if ver is not None else None


def build_self_dois(preprint: Optional[Mapping[str, Any]]) -> Set[str]:
    """Return DOIs identifying a preprint itself (linked DOI + OSF preprint DOI variants).

    Mirrors ``osf_sync.augmentation.flora_screening._build_self_dois`` so self-replication
    detection can be audited identically across both arms.
    """
    out: Set[str] = set()
    if not preprint:
        return out

    own_doi = normalize_doi(preprint.get("doi"))
    if own_doi:
        out.add(own_doi)

    links = preprint.get("links") or {}
    if isinstance(links, Mapping):
        own_preprint_doi = normalize_doi(links.get("preprint_doi"))
    else:
        own_preprint_doi = ""

    if not own_preprint_doi:
        # Fallback: construct common OSF preprint DOI prefixes from osf_id if missing
        return out

    out.add(own_preprint_doi)
    match = _OSF_DOI_RE.match(own_preprint_doi)
    if not match:
        return out

    prefix = match.group("prefix").lower()
    variant_id = match.group("id").lower()
    base, _ = parse_osf_id(variant_id)
    candidates = {base, variant_id}
    candidates.update(f"{base}_v{n}" for n in range(1, 31))
    for cid in candidates:
        d = normalize_doi(prefix + cid)
        if d:
            out.add(d)
    return out


def parse_iso_datetime(value: Any) -> Optional[dt.datetime]:
    """Parse an ISO-8601 date or timestamp into timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc) if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.timezone.utc)
    text = str(value).strip()
    if not text or text.upper() == "NA":
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = dt.datetime.strptime(text[:10], "%Y-%m-%d").date()
            return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def parse_crossref_date_parts_with_precision(date_obj: Any) -> Tuple[Optional[dt.date], int]:
    """Parse a Crossref date object and return ``(date, precision)`` where precision is 3=day, 2=month, 1=year."""
    if not isinstance(date_obj, Mapping):
        return None, 0
    parts_list = date_obj.get("date-parts")
    if not isinstance(parts_list, list) or not parts_list:
        return None, 0
    parts = parts_list[0]
    if not isinstance(parts, list) or not parts or not parts[0]:
        return None, 0
    try:
        year = int(parts[0])
        if len(parts) >= 3 and parts[1] and parts[2]:
            month = max(1, min(12, int(parts[1])))
            day = max(1, min(28 if month == 2 else 31, int(parts[2])))
            return dt.date(year, month, day), 3
        if len(parts) >= 2 and parts[1]:
            month = max(1, min(12, int(parts[1])))
            return dt.date(year, month, 1), 2
        return dt.date(year, 1, 1), 1
    except (TypeError, ValueError):
        return None, 0


def parse_crossref_date_parts(date_obj: Any) -> Optional[dt.date]:
    """Parse a Crossref date object ``{'date-parts': [[YYYY, M, D]]}``."""
    parsed, _ = parse_crossref_date_parts_with_precision(date_obj)
    return parsed


def earliest_crossref_public_date(work: Mapping[str, Any]) -> Tuple[Optional[dt.date], str]:
    """Return the earliest public/online publication date from a Crossref work record.

    Implements Decision 5a: when online-first and journal issue dates differ, the
    earliest public/online availability date governs both postprint screening and
    follow-up cutoff eligibility.

    Avoids the year-only/month-only padding trap (e.g. ``published: [[2026]]`` padded to
    ``2026-01-01`` falsely beating a real day-precision date like ``2026-06-18`` in the
    same year, which would wrongly flag a 2026 publication as a postprint).
    """
    candidates: list[tuple[dt.date, int, str]] = []
    for field in ("published-online", "published", "issued", "published-print", "created"):
        raw = work.get(field)
        parsed, prec = parse_crossref_date_parts_with_precision(raw)
        if parsed is None and isinstance(raw, Mapping) and raw.get("date-time"):
            dt_val = parse_iso_datetime(raw.get("date-time"))
            if dt_val is not None:
                parsed, prec = dt_val.date(), 3
        if parsed is not None:
            candidates.append((parsed, prec, field))
    if not candidates:
        return None, ""

    # Prefer full day-precision dates unless a coarser date is strictly an earlier year/month
    day_cands = [c for c in candidates if c[1] == 3]
    if day_cands:
        earliest_day = min(day_cands, key=lambda c: c[0])
        # Check if a coarser date is strictly earlier (earlier year for year-only, earlier year-month for month-only)
        earlier_coarse = [
            c
            for c in candidates
            if (c[1] == 1 and c[0].year < earliest_day[0].year)
            or (c[1] == 2 and (c[0].year, c[0].month) < (earliest_day[0].year, earliest_day[0].month))
        ]
        if earlier_coarse:
            best = min(earlier_coarse, key=lambda c: (c[0], -c[1]))
            return best[0], f"{best[2]}_coarse"
        return earliest_day[0], earliest_day[2]

    best = min(candidates, key=lambda c: (c[0], -c[1]))
    return best[0], best[2]


def normalize_outcome_label(value: Any) -> str:
    """Normalize a FLoRA replication outcome label to lowercase canonical form."""
    text = str(value or "").strip().lower()
    if text in {"successful", "success"}:
        return "successful"
    if text in {"failed", "failure"}:
        return "failed"
    if text == "mixed":
        return "mixed"
    return text if text and text != "na" else ""


def collapse_sparse_servers(
    providers: Iterable[str],
    *,
    min_n: int = 10,
    other_label: str = "other",
) -> Dict[str, str]:
    """Map provider IDs with fewer than ``min_n`` observations to ``other_label``."""
    counts: Dict[str, int] = {}
    for p in providers:
        key = str(p or "unknown").strip().lower() or "unknown"
        counts[key] = counts.get(key, 0) + 1
    return {k: (k if n >= min_n else other_label) for k, n in counts.items()}


def json_safe(obj: Any) -> Any:
    """Recursively convert DynamoDB Decimals and sets into JSON-serializable types."""
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    if isinstance(obj, set):
        return sorted(json_safe(x) for x in obj)
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(x) for x in obj]
    return obj
