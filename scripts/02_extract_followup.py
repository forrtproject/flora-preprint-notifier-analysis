#!/usr/bin/env python3
"""Follow-up data harvest and reference extraction for FLoRA-Notify (run on 8 March 2027).

Cutoff date is frozen in ``config/analysis_config.json`` (2027-03-07T23:59:59Z, Protocol §3.3).
Every stage is resumable and local: no writes to production tables, no email.

  1. ``metadata``  OSF versions and withdrawal status; candidate published versions from the DOI
                   linked on OSF, Crossref title and title+author search, and OpenAlex records that
                   merge preprint and article. Writes the blinded ``manual_review_vor_blinded.csv``.
  2. ``fetch``     Downloads the PDF each confirmed decision calls for: the published version, or
                   the updated OSF version. A PDF counts as the published version only if its first
                   pages show it; doubtful copies go to ``manual_review_vor_pdf_blinded.csv``.
  3. ``grobid``    Parses all downloaded PDFs (GitHub Actions through my_grobid, or a local server).
  4. ``extract``   Reads references from TEI, falling back to the list deposited in Crossref for
                   published versions without a usable PDF, then augments DOIs (Protocol §7.1).
                   Writes ``followup_documents.csv`` and ``followup_references.csv``.
  5. ``build-drop-review``  Blinded sheet of baseline originals that seem absent at follow-up.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

import requests
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from flora_analysis.common import (  # noqa: E402
    earliest_crossref_public_date,
    load_analysis_config,
    normalize_doi,
    parse_iso_datetime,
)
from flora_analysis.doi_augment import LocalDoiAugmenter  # noqa: E402
from flora_analysis import fulltext  # noqa: E402
from flora_analysis.vor_matching import (  # noqa: E402
    VOR_TYPES,
    assess_candidate,
    drop_redundant,
    is_possible_vor_doi,
)
from flora_analysis.followup_logic import (  # noqa: E402
    bibliography_completeness_ok,
    classify_followup_document,
    find_fuzzy_citation_match,
)

DEFAULT_NOTIFIER_ENV = REPO_ROOT.parent / "flora_preprint_notifier" / ".env"
OSF_API_BASE = "https://api.osf.io/v2"
CROSSREF_API_BASE = "https://api.crossref.org/works"
TEI_NS = {"tei": "http://www.tei-c.org/ns/1.0"}


def _session(mailto: str, osf_token: str = "") -> requests.Session:
    """Create a public HTTP session (never attaches OSF Authorization to non-OSF hosts)."""
    s = requests.Session()
    ua = f"FLoRA-Notify-Analysis/0.1 (mailto:{mailto})" if mailto else "FLoRA-Notify-Analysis/0.1"
    s.headers.update({"User-Agent": ua})
    # Store optional OSF token privately on the session instance so it is ONLY sent to api.osf.io
    s._osf_token = osf_token.strip()  # type: ignore[attr-defined]
    return s


def _get_json_with_retry(
    session: requests.Session,
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 25,
    max_attempts: int = 4,
) -> Tuple[int, Optional[Dict[str, Any]], str]:
    last_err = ""
    for attempt in range(1, max_attempts + 1):
        req_headers = dict(headers or {})
        osf_tok = getattr(session, "_osf_token", "")
        if osf_tok and "api.osf.io" in url and "Authorization" not in req_headers:
            req_headers["Authorization"] = f"Bearer {osf_tok}"
        try:
            resp = session.get(url, params=params, headers=req_headers, timeout=timeout)
            # If an expired/invalid OSF token is configured, drop it and retry unauthenticated
            if resp.status_code == 401 and "api.osf.io" in url and osf_tok:
                session._osf_token = ""  # type: ignore[attr-defined]
                continue
            if resp.status_code in (200, 404, 410):
                try:
                    data = resp.json() if resp.content else None
                except Exception:
                    data = None
                return resp.status_code, data, ""
            if resp.status_code in (429, 500, 502, 503, 504):
                wait = min(30.0, 1.5 ** attempt)
                time.sleep(wait)
                last_err = f"HTTP {resp.status_code}"
                continue
            return resp.status_code, None, f"HTTP {resp.status_code}"
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(min(20.0, 1.5 ** attempt))
    return 0, None, last_err


def _extract_osf_version_record(node: Mapping[str, Any]) -> Dict[str, Any]:
    attrs = node.get("attributes") or {}
    links = node.get("links") or {}
    rels = node.get("relationships") or {}
    primary_file_url = ""
    pf_links = (rels.get("primary_file") or {}).get("links") or {}
    if isinstance(pf_links, Mapping):
        primary_file_url = str((pf_links.get("related") or {}).get("href") or "")
    return {
        "osf_id": str(node.get("id") or ""),
        "date_created": str(attrs.get("date_created") or ""),
        "date_published": str(attrs.get("date_published") or ""),
        "date_modified": str(attrs.get("date_modified") or ""),
        "date_withdrawn": str(attrs.get("date_withdrawn") or ""),
        "is_withdrawn": bool(attrs.get("date_withdrawn")) or bool(attrs.get("is_withdrawn")),
        "is_published": attrs.get("is_published", True),
        "reviews_state": str(attrs.get("reviews_state") or ""),
        "linked_doi": normalize_doi(attrs.get("doi")),
        "preprint_doi": normalize_doi(links.get("preprint_doi")),
        "primary_file_api_url": primary_file_url,
        "title": " ".join(str(attrs.get("title") or "").split()),
    }


def fetch_osf_preprint_history(session: requests.Session, base_osf_id: str, osf_id: str) -> Dict[str, Any]:
    """Query OSF API for the preprint and all sibling versions."""
    out: Dict[str, Any] = {
        "base_osf_id": base_osf_id,
        "baseline_osf_id": osf_id,
        "checked_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "osf_check_ok": False,
        "whole_preprint_withdrawn": False,
        "http_status": 0,
        "error": "",
        "versions": [],
    }
    status, data, err = _get_json_with_retry(session, f"{OSF_API_BASE}/preprints/{base_osf_id}/")
    out["http_status"] = status
    if status == 410:
        out["osf_check_ok"] = True
        out["whole_preprint_withdrawn"] = True
        return out
    if status != 200 or not isinstance(data, Mapping) or not data.get("data"):
        out["error"] = err or f"OSF status {status}"
        return out

    root_rec = _extract_osf_version_record(data["data"])
    versions_by_id: Dict[str, Dict[str, Any]] = {root_rec["osf_id"]: root_rec}

    v_status, v_data, v_err = _get_json_with_retry(
        session,
        f"{OSF_API_BASE}/preprints/{base_osf_id}/versions/",
        params={"page[size]": 50},
    )
    if v_status == 200 and isinstance(v_data, Mapping):
        for item in v_data.get("data") or []:
            rec = _extract_osf_version_record(item)
            if rec["osf_id"]:
                versions_by_id[rec["osf_id"]] = rec

    else:
        # Without the version list an update could be missed and coded as "unchanged"
        out["error"] = f"OSF version list: {v_err or v_status}"
        return out

    out["osf_check_ok"] = True
    out["versions"] = sorted(versions_by_id.values(), key=lambda x: x.get("date_created") or "")
    out["whole_preprint_withdrawn"] = bool(out["versions"]) and all(v.get("is_withdrawn") for v in out["versions"])
    return out


CANDIDATE_SCHEMA = 2  # bump when the cached candidate record changes


def _first(value: Any) -> str:
    return " ".join(str(value[0]).split()) if isinstance(value, list) and value else ""


def _surnames(work: Mapping[str, Any]) -> List[str]:
    return [str(x.get("family") or x.get("name") or "") for x in work.get("author") or [] if isinstance(x, Mapping)]


def _candidate(work: Mapping[str, Any], source: str) -> Dict[str, Any]:
    earliest, field = earliest_crossref_public_date(work)
    title, sub = _first(work.get("title")), _first(work.get("subtitle"))
    return {
        "doi": normalize_doi(work.get("DOI")),
        "source": source,
        "title": f"{title}: {sub}" if sub and sub.lower() not in title.lower() else title,
        "authors": _surnames(work),
        "abstract": " ".join(re.sub(r"<[^>]+>", " ", str(work.get("abstract") or "")).split())[:4000],
        "type": str(work.get("type") or ""),
        "container_title": _first(work.get("container-title")),
        "earliest_public_date": earliest.isoformat() if earliest else "",
        "earliest_date_field": field,
        "reference_count": int(work.get("reference-count") or len(work.get("reference") or [])),
    }


def fetch_vor_candidates_metadata(
    session: requests.Session,
    *,
    linked_doi: str,
    titles: Sequence[str],
    preprint_dois: Sequence[str],
    first_date: str,
) -> Dict[str, Any]:
    """Collect every record that could be the published version; filtering happens offline later."""
    out: Dict[str, Any] = {
        "schema": CANDIDATE_SCHEMA,
        "checked_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "crossref_check_ok": False,
        "openalex_check_ok": False,
        "preprint_authors": [],
        "preprint_abstract": "",
        "candidates": [],
        "error": "",
    }
    found: Dict[str, Dict[str, Any]] = {}

    def add(work: Mapping[str, Any], source: str) -> None:
        doi = normalize_doi(work.get("DOI"))
        if not is_possible_vor_doi(doi) or (source != "osf_linked_doi" and work.get("type") not in VOR_TYPES):
            return
        if doi in found:
            if source not in found[doi]["sources"]:
                found[doi]["sources"].append(source)
        else:
            found[doi] = {**_candidate(work, source), "sources": [source]}

    def lookup(doi: str) -> Tuple[int, Mapping[str, Any]]:
        st, data, _ = _get_json_with_retry(session, f"{CROSSREF_API_BASE}/{quote(doi, safe='/')}")
        msg = data.get("message") if isinstance(data, Mapping) else None
        return st, msg if isinstance(msg, Mapping) else {}

    # The preprint's own Crossref record gives authors and abstract (latest version first)
    for doi in list(reversed(preprint_dois))[:2]:
        st, work = lookup(doi)
        if work.get("author"):
            out["preprint_authors"] = _surnames(work)
            out["preprint_abstract"] = _candidate(work, "")["abstract"]
            break

    if linked_doi and is_possible_vor_doi(linked_doi):
        st, work = lookup(linked_doi)
        if work:
            add(work, "osf_linked_doi")
        elif st == 0:
            out["error"] = "linked DOI lookup failed"
            return out

    title = titles[-1] if titles else ""
    if title:
        base = {"filter": ",".join(f"type:{t}" for t in sorted(VOR_TYPES)), "query.title": title}
        queries = [({**base, "rows": 5}, "crossref_title")]
        surnames = [a for a in out["preprint_authors"] if a][:3]
        if surnames:
            dated = f"{base['filter']},from-pub-date:{first_date[:4]}" if first_date else base["filter"]
            queries.append(({**base, "filter": dated, "query.author": " ".join(surnames), "rows": 10}, "crossref_title_author"))
        for params, source in queries:
            st, data, err = _get_json_with_retry(session, CROSSREF_API_BASE, params=params)
            if st != 200 or not isinstance(data, Mapping):
                out["error"] = f"{source} search failed: {err or st}"
                return out
            for work in (data.get("message") or {}).get("items") or []:
                add(work, source)
    out["crossref_check_ok"] = True

    # OpenAlex merges many preprints with their article, including retitled ones
    if preprint_dois:
        params = {"filter": "doi:" + "|".join(preprint_dois[-20:]), "select": "doi,locations", "per-page": 25}
        if os.getenv("OPENALEX_API_KEY"):
            params["api_key"] = os.environ["OPENALEX_API_KEY"]
        st, data, err = _get_json_with_retry(session, "https://api.openalex.org/works", params=params)
        if st == 200 and isinstance(data, Mapping):
            out["openalex_check_ok"] = True
            dois = set()
            for w in data.get("results") or []:
                urls = [w.get("doi")] + [loc.get("landing_page_url") for loc in w.get("locations") or []]
                dois |= {normalize_doi(u) for u in urls if u and "doi.org/10." in str(u)}
            for doi in sorted(d for d in dois if is_possible_vor_doi(d)):
                if doi in found:
                    found[doi]["sources"].append("openalex_same_work")
                else:
                    add(lookup(doi)[1], "openalex_same_work")
        else:
            out["error"] = f"OpenAlex lookup failed: {err or st}"
    out["candidates"] = list(found.values())
    return out


def parse_tei_references_xml(tei_xml_path: Path) -> List[Dict[str, Any]]:
    """Parse structured & raw references from a GROBID TEI XML file (no DB side effects)."""
    tree = ET.parse(tei_xml_path)
    root = tree.getroot()
    refs: List[Dict[str, Any]] = []
    for idx, bibl in enumerate(root.findall(".//tei:listBibl/tei:biblStruct", TEI_NS), start=1):
        ref_id = bibl.attrib.get("{http://www.w3.org/XML/1998/namespace}id") or f"b{idx}"
        raw_note = bibl.find("tei:note[@type='raw_reference']", TEI_NS)
        raw_text = " ".join("".join(raw_note.itertext()).split()) if raw_note is not None else ""
        analytic_title = bibl.find(".//tei:analytic/tei:title", TEI_NS)
        monogr_title = bibl.find(".//tei:monogr/tei:title", TEI_NS)
        title_el = analytic_title if analytic_title is not None else monogr_title
        title = " ".join("".join(title_el.itertext()).split()) if title_el is not None else ""
        journal = (
            " ".join("".join(monogr_title.itertext()).split())
            if (analytic_title is not None and monogr_title is not None)
            else ""
        )
        authors: List[str] = []
        for pers in bibl.findall(".//tei:author/tei:persName", TEI_NS):
            fn = " ".join("".join(el.itertext()).strip() for el in pers.findall("tei:forename", TEI_NS))
            sn = " ".join("".join(el.itertext()).strip() for el in pers.findall("tei:surname", TEI_NS))
            full = " ".join(f"{fn} {sn}".split())
            if full:
                authors.append(full)
        doi_el = bibl.find(".//tei:idno[@type='DOI']", TEI_NS)
        doi = normalize_doi("".join(doi_el.itertext())) if doi_el is not None else ""
        date_el = bibl.find(".//tei:imprint/tei:date", TEI_NS)
        year = (date_el.attrib.get("when", "")[:4] if date_el is not None else "")
        refs.append(
            {
                "ref_id": ref_id,
                "doi": doi,
                "doi_source": "tei" if doi else "",
                "title": title,
                "journal": journal,
                "authors": authors,
                "year": year,
                "raw_citation": raw_text,
            }
        )
    return refs


def _load_csv(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _write_csv(path: Path, fieldnames: Sequence[str], rows: Iterable[Mapping[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in fieldnames})
            n += 1
    return n


def _select_eligible_rows(
    cohort_rows: Sequence[Mapping[str, str]],
    *,
    sample_n: int = 0,
    sample_seed: int = 42,
    sample_ids_file: Optional[Path] = None,
) -> List[Mapping[str, str]]:
    eligible = [r for r in cohort_rows if str(r.get("baseline_exclusion_flag")).lower() != "true"]
    if sample_ids_file and sample_ids_file.exists():
        wanted = {line.strip() for line in sample_ids_file.read_text(encoding="utf-8").splitlines() if line.strip()}
        return [r for r in eligible if r["osf_id"] in wanted]
    if sample_n > 0 and sample_n < len(eligible):
        rng = random.Random(sample_seed)
        chosen_idx = sorted(rng.sample(range(len(eligible)), sample_n))
        return [eligible[i] for i in chosen_idx]
    return eligible


def stage_metadata(
    *,
    eligible_rows: Sequence[Mapping[str, str]],
    out_dir: Path,
    cutoff_utc: dt.datetime,
    mailto: str,
    osf_token: str,
    workers: int = 4,
) -> None:
    cache_dir = out_dir / "cache" / "metadata"
    cache_dir.mkdir(parents=True, exist_ok=True)

    def _process_one(row: Mapping[str, str]) -> Tuple[Mapping[str, str], Dict[str, Any]]:
        oid = row["osf_id"]
        base_id = row["base_osf_id"]
        cache_path = cache_dir / f"{oid}.json"
        payload = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else None
        need_osf = payload is None or not bool((payload.get("osf") or {}).get("osf_check_ok"))
        cr_old = (payload or {}).get("crossref") or {}
        need_cr = not (
            cr_old.get("crossref_check_ok") and cr_old.get("openalex_check_ok") and cr_old.get("schema") == CANDIDATE_SCHEMA
        )
        if need_osf or need_cr:
            sess = _session(mailto=mailto, osf_token=osf_token)
            osf_meta = fetch_osf_preprint_history(sess, base_id, oid) if need_osf else payload["osf"]
            versions = osf_meta.get("versions") or []
            linked_doi = normalize_doi(row.get("baseline_pub_doi"))
            for v in reversed(versions):
                if v.get("linked_doi") and "osf.io/" not in v["linked_doi"]:
                    linked_doi = v["linked_doi"]
                    break
            titles = list(dict.fromkeys([row.get("title", "")] + [v.get("title", "") for v in versions]))
            preprint_dois = list(dict.fromkeys(
                d for d in [normalize_doi(row.get("baseline_preprint_doi"))] + [v.get("preprint_doi") for v in versions] if d
            ))
            cr_meta = (
                fetch_vor_candidates_metadata(
                    sess,
                    linked_doi=linked_doi,
                    titles=[t for t in titles if t],
                    preprint_dois=preprint_dois,
                    first_date=min((v["date_created"] for v in versions if v.get("date_created")), default=row.get("date_created", "")),
                )
                if need_cr
                else payload["crossref"]
            )
            payload = {
                "osf_id": oid,
                "base_osf_id": base_id,
                "baseline_date_created": row.get("date_created", ""),
                "cutoff_utc": cutoff_utc.isoformat(),
                "osf": osf_meta,
                "crossref": cr_meta,
            }
            cache_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return row, payload

    results_by_id: Dict[str, Tuple[Mapping[str, str], Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(_process_one, row): row["osf_id"] for row in eligible_rows}
        done = 0
        for fut in as_completed(futs):
            row, payload = fut.result()
            results_by_id[row["osf_id"]] = (row, payload)
            done += 1
            if done % 25 == 0 or done == len(eligible_rows):
                print(f"  [metadata] Processed {done}/{len(eligible_rows)} preprints")

    review_rows: List[Dict[str, Any]] = []
    for row in eligible_rows:
        review_rows += build_vor_review_rows(row, results_by_id[row["osf_id"]][1])
    # Near-certain matches first, so the reviewer can confirm those in one sweep
    review_rows.sort(key=lambda r: (r["tier"], r["osf_id"]))

    # Decisions already entered are kept when the sheet is rebuilt
    review_path = out_dir / "manual_review_vor_blinded.csv"
    decided = {(r["osf_id"], r["candidate_doi"]): r for r in _load_csv(review_path) if str(r.get("reviewer_decision") or "").strip()}
    for r in review_rows:
        old = decided.pop((r["osf_id"], r["candidate_doi"]), None)
        if old:
            r.update({k: old.get(k, "") for k in ("reviewer_decision", "reviewer_earliest_date_override", "reviewer_notes")})
    for old in decided.values():  # a decided row never disappears
        if old["osf_id"] in results_by_id:
            review_rows.append({**{k: "" for k in VOR_REVIEW_FIELDS}, **{k: v for k, v in old.items() if k in VOR_REVIEW_FIELDS}, "tier": "Z"})
    _write_csv(review_path, VOR_REVIEW_FIELDS, review_rows)
    n_fail = sum(1 for _, pl in results_by_id.values() if not pl["crossref"].get("openalex_check_ok") or not pl["crossref"].get("crossref_check_ok"))
    print(f"[metadata] {len(review_rows)} candidates for {len({r['osf_id'] for r in review_rows})} preprints -> {review_path}")
    n_osf = sum(1 for _, pl in results_by_id.values() if not pl["osf"].get("osf_check_ok"))
    if n_fail or n_osf:
        print(f"[metadata] incomplete checks: {n_osf} OSF, {n_fail} Crossref/OpenAlex; rerun this stage")


VOR_REVIEW_FIELDS = [
    "tier", "osf_id", "base_osf_id", "baseline_date_created", "first_version_date", "baseline_title", "preprint_authors",
    "candidate_source", "candidate_doi", "candidate_url", "candidate_title", "candidate_authors", "title_similarity",
    "authors_shared", "author_overlap", "abstract_similarity", "match_reason", "container_title",
    "earliest_public_date", "earliest_date_field",
    "reviewer_decision",  # confirmed_vor | confirmed_postprint | not_same_paper
    "reviewer_earliest_date_override", "reviewer_notes",
]


def build_vor_review_rows(row: Mapping[str, str], payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Reviewable candidates for one preprint. Arm and cluster are deliberately left out."""
    cr, versions = payload["crossref"], payload["osf"].get("versions") or []
    first = min((v["date_created"] for v in versions if v.get("date_created")), default=row.get("date_created", ""))
    first_dt = parse_iso_datetime(first)
    rows: List[Dict[str, Any]] = []
    for c in cr.get("candidates") or []:
        cand_dt = parse_iso_datetime(c.get("earliest_public_date"))
        sources = c.get("sources") or [c.get("source", "")]
        direct = [s for s in sources if s in ("osf_linked_doi", "openalex_same_work")]
        ev = assess_candidate(
            source=direct[0] if direct else sources[0],
            preprint_titles=[row.get("title", "")] + [v.get("title", "") for v in versions],
            preprint_authors=cr.get("preprint_authors") or [],
            preprint_abstract=cr.get("preprint_abstract") or "",
            first_version_date=first_dt.date() if first_dt else None,
            cand_title=c.get("title", ""),
            cand_authors=c.get("authors") or [],
            cand_abstract=c.get("abstract") or "",
            cand_date=cand_dt.date() if cand_dt else None,
        )
        if not ev.tier:
            continue
        rows.append({
            "tier": ev.tier,
            "osf_id": row["osf_id"],
            "base_osf_id": row["base_osf_id"],
            "baseline_date_created": row.get("date_created", "")[:10],
            "first_version_date": first[:10],
            "baseline_title": row.get("title", ""),
            "preprint_authors": "; ".join(cr.get("preprint_authors") or []),
            "candidate_source": "+".join(sources),
            "candidate_doi": c["doi"],
            "candidate_url": f"https://doi.org/{c['doi']}",
            "candidate_title": c.get("title", ""),
            "candidate_authors": "; ".join(c.get("authors") or []),
            "title_similarity": ev.title_similarity,
            "authors_shared": ev.authors_shared,
            "author_overlap": ev.author_overlap,
            "abstract_similarity": "" if ev.abstract_similarity is None else ev.abstract_similarity,
            "match_reason": ev.reason,
            "container_title": c.get("container_title", ""),
            "earliest_public_date": c.get("earliest_public_date", ""),
            "earliest_date_field": c.get("earliest_date_field", ""),
            "reviewer_decision": "", "reviewer_earliest_date_override": "", "reviewer_notes": "",
        })
    return drop_redundant(rows)


def load_confirmed_vors(review_path: Path, *, require_reviewed: bool) -> Dict[str, Dict[str, str]]:
    rows = _load_csv(review_path)
    unreviewed = [r for r in rows if not str(r.get("reviewer_decision") or "").strip()]
    if require_reviewed and unreviewed:
        raise SystemExit(f"Refusing --require-reviewed: {len(unreviewed)} rows in {review_path} lack reviewer_decision.")
    confirmed: Dict[str, Dict[str, str]] = {}
    for r in rows:
        if str(r.get("reviewer_decision") or "").strip().lower() not in {"confirmed_vor", "confirmed_postprint"}:
            continue
        other = confirmed.get(r["osf_id"])
        if other and other["candidate_doi"] != r["candidate_doi"]:
            raise SystemExit(f"{r['osf_id']} has two confirmed published versions; keep one in {review_path}")
        confirmed[r["osf_id"]] = r
    return confirmed


@dataclass
class DocumentPlan:
    """What the confirmed decisions call for, before knowing whether it can be read."""

    meta: Dict[str, Any]
    versions_by_id: Dict[str, Mapping[str, Any]]
    vor_doi: str
    vor_date: str
    vor_title: str
    vor_journal: str
    args: Dict[str, Any]
    probe: Any


def plan_document(row: Mapping[str, str], out_dir: Path, cutoff_utc: dt.datetime, rev: Optional[Mapping[str, str]]) -> Optional[DocumentPlan]:
    cache_path = out_dir / "cache" / "metadata" / f"{row['osf_id']}.json"
    if not cache_path.exists():
        return None
    meta = json.loads(cache_path.read_text(encoding="utf-8"))
    rev = rev or {}
    vor_doi = normalize_doi(rev.get("candidate_doi"))
    vor_date = rev.get("reviewer_earliest_date_override") or rev.get("earliest_public_date") or ""
    versions = meta["osf"].get("versions") or []
    args = dict(
        baseline_osf_id=row["osf_id"],
        baseline_date_created=row.get("date_created", ""),
        baseline_file_sha256="",
        cutoff_utc=cutoff_utc,
        osf_check_ok=bool(meta["osf"].get("osf_check_ok")),
        osf_whole_preprint_withdrawn=bool(meta["osf"].get("whole_preprint_withdrawn")),
        osf_versions=versions,
        crossref_check_ok=bool(meta["crossref"].get("crossref_check_ok")),
        confirmed_vor_doi=vor_doi,
        confirmed_vor_earliest_date=vor_date,
    )
    return DocumentPlan(
        meta=meta, versions_by_id={v["osf_id"]: v for v in versions}, vor_doi=vor_doi, vor_date=vor_date,
        vor_title=rev.get("candidate_title") or row.get("title", ""), vor_journal=rev.get("container_title") or "", args=args,
        probe=classify_followup_document(**args, vor_parse_ok=True, updated_preprint_parse_ok=True),
    )


FETCH_FIELDS = ["pdf_id", "osf_id", "kind", "doi", "status", "route", "version_check", "pdf_sha256", "error", "browser_tried", "checked_at_utc"]
VOR_PDF_REVIEW_FIELDS = [
    "osf_id", "doi", "journal", "route", "version_check", "pdf_sha256", "file", "first_lines",
    "reviewer_decision",  # accept | reject
    "reviewer_notes",
]


def stage_fetch(
    *,
    eligible_rows: Sequence[Mapping[str, str]],
    out_dir: Path,
    cutoff_utc: dt.datetime,
    mailto: str,
    osf_token: str,
    require_reviewed: bool,
    browser: bool,
    max_browser: int,
) -> None:
    """Download the PDFs that the confirmed decisions call for into ``work/pdfs``."""
    work = out_dir / "work"
    pdfs, raw, held = work / "pdfs", work / "raw", work / "held"
    for d in (pdfs, raw, held, work / "tei"):
        d.mkdir(parents=True, exist_ok=True)
    session = _session(mailto=mailto, osf_token=osf_token)
    confirmed = load_confirmed_vors(out_dir / "manual_review_vor_blinded.csv", require_reviewed=require_reviewed)
    log = {r["pdf_id"]: r for r in _load_csv(out_dir / "fetch_log.csv")}
    review_path = out_dir / "manual_review_vor_pdf_blinded.csv"
    reviews = {(r["osf_id"], r["pdf_sha256"]): r for r in _load_csv(review_path)}
    state = {"osf_failures": 0, "browser_left": max_browser if browser else 0}

    def save() -> None:
        _write_csv(out_dir / "fetch_log.csv", FETCH_FIELDS, [log[k] for k in sorted(log)])
        _write_csv(review_path, VOR_PDF_REVIEW_FIELDS, [reviews[k] for k in sorted(reviews)])

    def record(pdf_id: str, oid: str, kind: str, status: str, **kw: str) -> None:
        log[pdf_id] = {"pdf_id": pdf_id, "osf_id": oid, "kind": kind, "status": status,
                       "checked_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **kw}
        save()

    def install(src: Path, pdf_id: str) -> str:
        dest = pdfs / f"{pdf_id}.pdf"
        if dest.exists() and fulltext.sha256(dest) == fulltext.sha256(src):
            return fulltext.sha256(dest)
        shutil.copyfile(src, dest)
        (work / "tei" / f"{pdf_id}.tei.xml").unlink(missing_ok=True)  # never keep TEI of an earlier file
        return fulltext.sha256(dest)

    def fetch_osf(oid: str, version: Mapping[str, Any]) -> None:
        vid = str(version["osf_id"])
        if (pdfs / f"{vid}.pdf").exists() and log.get(vid, {}).get("status") == "ok":
            return
        st, data, err = _get_json_with_retry(session, str(version.get("primary_file_api_url") or ""))
        node = (data or {}).get("data") or {}
        url, name = (node.get("links") or {}).get("download"), str((node.get("attributes") or {}).get("name") or "file.pdf")
        ok, err = (False, err or f"OSF file record HTTP {st}")
        src = raw / f"{vid}{Path(name).suffix.lower() or '.pdf'}"
        if url:
            ok, err = fulltext.download(session, url, src)
        if ok and not fulltext.is_pdf(src):
            converted = raw / f"{vid}__converted.pdf"
            ok = src.suffix in {".docx", ".doc", ".odt", ".rtf"} and fulltext.convert_to_pdf(src, converted)
            src, err = converted, "" if ok else f"not a PDF and not convertible ({src.suffix})"
        state["osf_failures"] = 0 if ok or not err.startswith(("HTTP 5", "HTTP 403", "HTTP 429", "Conn", "Read")) else state["osf_failures"] + 1
        record(vid, oid, "osf_version", "ok" if ok else "failed", route="osf", error=err, pdf_sha256=install(src, vid) if ok else "")
        if state["osf_failures"] >= 5:
            raise SystemExit("Five OSF downloads in a row failed on OSF's side; rerun --stage fetch later")

    def fetch_vor(oid: str, plan: DocumentPlan) -> bool:
        pdf_id = f"{oid}__vor"
        manual = [out_dir / "manual_pdfs" / f"{n}.pdf" for n in (oid, plan.vor_doi.replace("/", "_"), plan.vor_doi.replace("/", "--"))]
        manual_pdf = next((m for m in manual if fulltext.is_pdf(m)), None)
        prev = log.get(pdf_id, {})
        if prev.get("status") == "ok" and prev.get("doi") == plan.vor_doi and (pdfs / f"{pdf_id}.pdf").exists() and not manual_pdf:
            return True
        # A decision about another DOI must not leave its file behind
        if prev.get("doi") != plan.vor_doi or prev.get("status") != "ok":
            (pdfs / f"{pdf_id}.pdf").unlink(missing_ok=True)
            (work / "tei" / f"{pdf_id}.tei.xml").unlink(missing_ok=True)

        tried = prev.get("browser_tried", "") if prev.get("doi") == plan.vor_doi else ""
        if state["browser_left"] > 0 and not tried and not manual_pdf:
            state["browser_left"] -= 1  # failed papers must not use up the next run's allowance
            use_browser, tried = True, "yes"
        else:
            use_browser = False
        found = [("manual_pdf", manual_pdf)] if manual_pdf else fulltext.fetch_vor_candidates(
            session, doi=plan.vor_doi, title=plan.vor_title, mailto=mailto, scratch=work / "scratch", browser=use_browser)
        seen: List[str] = []
        for route, path in found:
            digest = fulltext.sha256(path)
            check = fulltext.classify_vor_pdf(path, vor_doi=plan.vor_doi, title=plan.vor_title, journal=plan.vor_journal)
            decision = str(reviews.get((oid, digest), {}).get("reviewer_decision") or "").strip().lower()
            if decision == "accept" or (check == "published" and decision != "reject"):
                record(pdf_id, oid, "vor", "ok", doi=plan.vor_doi, route=route, browser_tried=tried,
                       version_check="reviewer_accepted" if decision == "accept" else check, pdf_sha256=install(path, pdf_id))
                return True
            seen.append(f"{route}:{check}")
            if not decision:
                keep = held / f"{oid}__{digest[:10]}.pdf"
                shutil.copyfile(path, keep)
                reviews[(oid, digest)] = {
                    "osf_id": oid, "doi": plan.vor_doi, "journal": plan.vor_journal, "route": route, "version_check": check,
                    "pdf_sha256": digest, "file": str(keep.relative_to(out_dir)),
                    "first_lines": " ".join(fulltext.pdf_text(path, 1, 1).split())[:300],
                    "reviewer_decision": "", "reviewer_notes": "",
                }
        record(pdf_id, oid, "vor", "not_published_version" if seen else "not_found", doi=plan.vor_doi, browser_tried=tried,
               error="; ".join(seen), version_check=seen[-1].split(":")[1] if seen else "")
        return False

    for i, row in enumerate(eligible_rows, start=1):
        oid = row["osf_id"]
        plan = plan_document(row, out_dir, cutoff_utc, confirmed.get(oid))
        if plan is None:
            continue
        if plan.probe.followup_status == "version_of_record":
            if not fetch_vor(oid, plan) and plan.probe.fallback_preprint_osf_id in plan.versions_by_id:
                fetch_osf(oid, plan.versions_by_id[plan.probe.fallback_preprint_osf_id])
        elif plan.probe.followup_status == "updated_preprint" and plan.probe.selected_osf_id in plan.versions_by_id:
            fetch_osf(oid, plan.versions_by_id[plan.probe.selected_osf_id])
        if i % 25 == 0 or i == len(eligible_rows):
            print(f"  [fetch] {i}/{len(eligible_rows)}", flush=True)
    # Doubtful copies of papers since found elsewhere need no decision
    reviews = {k: r for k, r in reviews.items()
               if str(r.get("reviewer_decision") or "").strip() or log.get(f"{k[0]}__vor", {}).get("status") != "ok"}
    save()
    counts: Dict[str, int] = {}
    for r in log.values():
        key = f"{r['kind']} {r['status']}"
        counts[key] = counts.get(key, 0) + 1
    print("[fetch] " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
    open_reviews = sum(1 for r in reviews.values() if not str(r.get("reviewer_decision") or "").strip())
    if open_reviews:
        print(f"[fetch] {open_reviews} copies are not clearly the published version -> {review_path}")


def stage_extract(
    *,
    eligible_rows: Sequence[Mapping[str, str]],
    pairs: Sequence[Mapping[str, str]],
    out_dir: Path,
    cutoff_utc: dt.datetime,
    mailto: str,
    require_reviewed: bool,
    skip_doi_augment: bool,
) -> None:
    tei_dir = out_dir / "work" / "tei"
    session = _session(mailto=mailto)
    confirmed = load_confirmed_vors(out_dir / "manual_review_vor_blinded.csv", require_reviewed=require_reviewed)
    fetch_log = {r["pdf_id"]: r for r in _load_csv(out_dir / "fetch_log.csv")}
    grobid = fulltext.load_grobid_results(tei_dir)
    augmenter = None if skip_doi_augment else LocalDoiAugmenter(cache_path=out_dir / "cache" / "api_cache.sqlite", mailto=mailto)
    ref_cache = out_dir / "cache" / "extracted_refs"
    ref_cache.mkdir(parents=True, exist_ok=True)
    unfinished: List[str] = []

    targets: Dict[str, set] = {}
    for pair in pairs:
        targets.setdefault(pair["osf_id"], set()).update(
            d for d in (normalize_doi(pair["original_doi"]), normalize_doi(pair["replication_doi"])) if d)

    def target_titles(oid: str) -> Optional[List[str]]:
        titles = [augmenter.fetch_title(d) for d in sorted(targets.get(oid, ()))]
        return titles if all(titles) else None  # with a title missing, search for every reference

    def augmented(key: str, oid: str, refs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Augment once per distinct input list, so a new file can never reuse an old result."""
        digest = hashlib.sha256(json.dumps(refs, sort_keys=True).encode()).hexdigest()[:16]
        path = ref_cache / f"{key}__{digest}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        if augmenter is not None:
            before = augmenter.failed_lookups
            refs = augmenter.augment_references(refs, target_titles=target_titles(oid))
            if augmenter.failed_lookups > before:
                unfinished.append(key)  # an outage must not be recorded as "no DOI"
            else:
                path.write_text(json.dumps(refs), encoding="utf-8")
        return refs

    def from_tei(oid: str, pdf_id: str) -> Tuple[List[Dict[str, Any]], str]:
        """References and, if there are none, the step that failed."""
        tei, entry = tei_dir / f"{pdf_id}.tei.xml", fetch_log.get(pdf_id, {})
        if entry.get("status") != "ok":
            return [], "not_fetched" if not entry else f"download_{entry['status']}"
        res = grobid.get(pdf_id, {})
        if not tei.exists():
            return [], f"grobid_{res.get('status', 'not_run')}"
        if res.get("pdf_sha256") and res["pdf_sha256"] != entry.get("pdf_sha256"):
            return [], "grobid_stale"
        refs = parse_tei_references_xml(tei)
        return (augmented(pdf_id, oid, refs), "") if refs else ([], "grobid_no_references")

    def from_crossref(oid: str, doi: str) -> List[Dict[str, Any]]:
        st, data, _ = _get_json_with_retry(session, f"{CROSSREF_API_BASE}/{quote(doi, safe='/')}")
        deposited = ((data or {}).get("message") or {}).get("reference") or [] if st == 200 else []
        refs = [
            {
                "ref_id": f"cr{i}",
                "doi": normalize_doi(r.get("DOI")),
                "doi_source": "crossref_deposit" if r.get("DOI") else "",
                "title": str(r.get("article-title") or r.get("volume-title") or ""),
                "journal": str(r.get("journal-title") or ""),
                "authors": [str(r["author"]).strip()] if r.get("author") else [],
                "year": str(r.get("year") or ""),
                "raw_citation": str(r.get("unstructured") or ""),
            }
            for i, r in enumerate(deposited, start=1)
        ]
        return augmented(f"{oid}__crossref", oid, refs) if refs else []

    doc_rows: List[Dict[str, Any]] = []
    ref_rows: List[Dict[str, Any]] = []
    fallback_rows: List[Dict[str, Any]] = []
    try:
        for idx, row in enumerate(eligible_rows, start=1):
            oid, baseline_n = row["osf_id"], int(row.get("total_references") or 0)
            plan = plan_document(row, out_dir, cutoff_utc, confirmed.get(oid))
            doc: Dict[str, Any] = {"osf_id": oid, "base_osf_id": row["base_osf_id"], "followup_ref_count": 0, "fallback_ref_count": 0}
            if plan is None:
                doc.update(followup_status="metadata_check_failed", selected_source="none", bibliography_complete=False,
                           selection_reason="Metadata cache missing; run --stage metadata first")
                doc_rows.append(doc)
                continue

            def complete(refs: Sequence[Any]) -> bool:
                return bibliography_completeness_ok(baseline_ref_count=baseline_n, followup_ref_count=len(refs))

            refs: List[Dict[str, Any]] = []
            fb_refs: List[Dict[str, Any]] = []
            vor_ok: Optional[bool] = None
            upd_ok: Optional[bool] = None
            method = fb_status = pdf_id = grobid_problem = ""
            if plan.probe.followup_status == "version_of_record":
                pdf_id = f"{oid}__vor"
                refs, grobid_problem = from_tei(oid, pdf_id)
                if refs and not complete(refs):
                    grobid_problem = f"incomplete_grobid_list_{len(refs)}"
                if not grobid_problem:
                    method = "vor_pdf_grobid"
                else:
                    pdf_id, refs = "", from_crossref(oid, plan.vor_doi)
                    method = "crossref_reference_deposit" if complete(refs) else "inaccessible"
                vor_ok = method != "inaccessible"
                fb = plan.probe.fallback_preprint_osf_id
                if not vor_ok and fb in plan.versions_by_id:
                    fb_refs, _ = from_tei(oid, fb)
                    fb_status = "updated_preprint_parsed" if complete(fb_refs) else "updated_preprint_parse_failed"
                    fb_refs = fb_refs if complete(fb_refs) else []
            elif plan.probe.followup_status == "updated_preprint":
                pdf_id = plan.probe.selected_osf_id
                refs, grobid_problem = from_tei(oid, pdf_id)
                upd_ok = complete(refs)
                if refs and not upd_ok:
                    grobid_problem = f"incomplete_grobid_list_{len(refs)}"
                method = "osf_grobid" if upd_ok else grobid_problem

            final = classify_followup_document(**plan.args, vor_parse_ok=vor_ok, updated_preprint_parse_ok=upd_ok)
            if vor_ok is False or upd_ok is False:
                refs = []
            entry = fetch_log.get(pdf_id, {}) if refs else {}
            doc.update(
                followup_status=final.followup_status, selected_source=final.selected_source,
                selected_osf_id=final.selected_osf_id, selected_doi=final.selected_doi,
                selected_public_date=final.selected_public_date, retrieval_method=method,
                pdf_route=entry.get("route", ""), pdf_version_check=entry.get("version_check", ""),
                document_sha256=entry.get("pdf_sha256", ""),
                grobid_digest=grobid.get(pdf_id, {}).get("grobid_digest", "") if entry else "",
                grobid_problem=grobid_problem, followup_ref_count=len(refs),
                bibliography_complete=final.followup_status == "confirmed_unchanged" or complete(refs),
                fallback_preprint_status=fb_status, fallback_preprint_osf_id=final.fallback_preprint_osf_id,
                fallback_ref_count=len(fb_refs), selection_reason=final.selection_reason,
            )
            doc_rows.append(doc)
            ref_rows += [{"osf_id": oid, "base_osf_id": row["base_osf_id"], "phase": "followup", **r} for r in refs]
            fallback_rows += [{"osf_id": oid, "base_osf_id": row["base_osf_id"], "phase": "followup_fallback", **r} for r in fb_refs]
            if idx % 10 == 0 or idx == len(eligible_rows):
                print(f"  [extract] {idx}/{len(eligible_rows)} (references so far: {len(ref_rows)})", flush=True)
    finally:
        if augmenter is not None:
            augmenter.close()
    if unfinished:
        raise SystemExit(f"DOI lookups failed for {len(unfinished)} documents ({', '.join(unfinished[:5])} ...); "
                         "nothing written. Rerun --stage extract; finished lookups are kept")

    _write_csv(
        out_dir / "followup_documents.csv",
        [
            "osf_id", "base_osf_id", "followup_status", "selected_source", "selected_osf_id", "selected_doi",
            "selected_public_date", "retrieval_method", "pdf_route", "pdf_version_check", "document_sha256", "grobid_digest",
            "grobid_problem", "followup_ref_count", "bibliography_complete", "fallback_preprint_status",
            "fallback_preprint_osf_id", "fallback_ref_count", "selection_reason",
        ],
        doc_rows,
    )
    ref_fields = ["osf_id", "base_osf_id", "phase", "ref_id", "doi", "doi_source", "title", "journal", "year", "raw_citation"]
    _write_csv(out_dir / "followup_references.csv", ref_fields, ref_rows)
    _write_csv(out_dir / "followup_fallback_references.csv", ref_fields, fallback_rows)
    print(f"[extract] Wrote {len(doc_rows)} documents and {len(ref_rows)} references to {out_dir}")


def stage_build_drop_review(*, baseline_dir: Path, out_dir: Path) -> None:
    """Create blinded review sheet for every apparent 'original dropped' case."""
    pairs = _load_csv(baseline_dir / "baseline_pairs.csv")
    base_refs = _load_csv(baseline_dir / "baseline_references.csv")
    docs = _load_csv(out_dir / "followup_documents.csv")
    fu_refs = _load_csv(out_dir / "followup_references.csv")

    base_ref_by_key: Dict[Tuple[str, str], Mapping[str, str]] = {
        (r["osf_id"], normalize_doi(r.get("doi"))): r for r in base_refs if normalize_doi(r.get("doi"))
    }
    fu_refs_by_osf: Dict[str, List[Mapping[str, str]]] = {}
    for r in fu_refs:
        fu_refs_by_osf.setdefault(r["osf_id"], []).append(r)

    parsed_osfs = {
        d["osf_id"]
        for d in docs
        if d.get("followup_status") in {"version_of_record", "updated_preprint"}
        and str(d.get("bibliography_complete")).lower() == "true"
    }

    seen_orig: set[Tuple[str, str]] = set()
    drop_rows: List[Dict[str, Any]] = []
    for p in pairs:
        oid = p["osf_id"]
        orig_doi = normalize_doi(p["original_doi"])
        if oid not in parsed_osfs or (oid, orig_doi) in seen_orig:
            continue
        seen_orig.add((oid, orig_doi))
        f_refs = fu_refs_by_osf.get(oid, [])
        f_dois = {normalize_doi(r.get("doi")) for r in f_refs if normalize_doi(r.get("doi"))}
        if orig_doi in f_dois:
            continue
        bref = base_ref_by_key.get((oid, orig_doi), {})
        fuzzy_hit, fuzzy_score, best_raw = find_fuzzy_citation_match(
            baseline_raw_citation=bref.get("raw_citation", ""),
            baseline_title=bref.get("title", ""),
            followup_refs=f_refs,
        )
        drop_rows.append(
            {
                "osf_id": oid,
                "original_doi": orig_doi,
                "baseline_title": bref.get("title", ""),
                "baseline_raw_citation": bref.get("raw_citation", "")[:300],
                "fuzzy_match_in_followup": fuzzy_hit,
                "fuzzy_similarity": fuzzy_score,
                "closest_followup_citation": best_raw,
                "reviewer_decision": "",  # Fill: confirmed_dropped | still_cited | unresolved_parse
                "reviewer_notes": "",
            }
        )

    out_path = out_dir / "manual_review_drops_blinded.csv"
    _write_csv(
        out_path,
        [
            "osf_id", "original_doi", "baseline_title", "baseline_raw_citation",
            "fuzzy_match_in_followup", "fuzzy_similarity", "closest_followup_citation",
            "reviewer_decision", "reviewer_notes",
        ],
        drop_rows,
    )
    print(f"[build-drop-review] Wrote {len(drop_rows)} apparent-drop rows -> {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="FLoRA-Notify follow-up extraction (run on 8 March 2027).")
    parser.add_argument("--stage", required=True, choices=["metadata", "fetch", "grobid", "extract", "build-drop-review"])
    parser.add_argument("--env-file", type=Path, default=DEFAULT_NOTIFIER_ENV)
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "config" / "analysis_config.json")
    parser.add_argument("--baseline-dir", type=Path, default=REPO_ROOT / "data" / "baseline")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "data" / "followup")
    parser.add_argument("--grobid-backend", choices=["actions", "local"], default="actions")
    parser.add_argument("--grobid-url", type=str, default="http://localhost:8070", help="Server for --grobid-backend local")
    parser.add_argument("--vor-browser", action="store_true",
                        help="Let download-paper use the running, signed-in Chrome, through OpenCode browse only")
    parser.add_argument("--max-browser", type=int, default=30, help="Browser fetches per run (library licences limit bulk downloads)")
    parser.add_argument("--sample-n", type=int, default=0, help="Deterministic random sample size for dry-run testing")
    parser.add_argument("--sample-seed", type=int, default=42)
    parser.add_argument("--sample-ids-file", type=Path, default=None, help="Optional newline-delimited osf_id list")
    parser.add_argument("--require-reviewed", action="store_true", help="Fail if any blinded VoR review row is blank")
    parser.add_argument("--skip-doi-augment", action="store_true", help="Skip Crossref/OpenAlex DOI augmentation (debug only)")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent workers for metadata stage (polite pool)")
    args = parser.parse_args()

    if args.env_file.exists():
        load_dotenv(args.env_file, override=False)

    cfg = load_analysis_config(args.config)
    cutoff_utc = parse_iso_datetime(cfg["dates"]["followup_cutoff_utc"])
    assert cutoff_utc is not None, "Invalid followup_cutoff_utc in analysis_config.json"

    mailto = os.getenv("CROSSREF_MAILTO") or os.getenv("OPENALEX_MAILTO") or ""
    osf_token = os.getenv("OSF_API_TOKEN", "")
    cohort_rows = _load_csv(args.baseline_dir / "cohort.csv")
    eligible_rows = _select_eligible_rows(
        cohort_rows,
        sample_n=args.sample_n,
        sample_seed=args.sample_seed,
        sample_ids_file=args.sample_ids_file,
    )

    if args.stage == "metadata":
        stage_metadata(
            eligible_rows=eligible_rows,
            out_dir=args.out_dir,
            cutoff_utc=cutoff_utc,
            mailto=mailto,
            osf_token=osf_token,
            workers=args.workers,
        )
    elif args.stage == "fetch":
        stage_fetch(
            eligible_rows=eligible_rows, out_dir=args.out_dir, cutoff_utc=cutoff_utc, mailto=mailto, osf_token=osf_token,
            require_reviewed=args.require_reviewed, browser=args.vor_browser, max_browser=args.max_browser,
        )
    elif args.stage == "grobid":
        pdf_dir, tei_dir = args.out_dir / "work" / "pdfs", args.out_dir / "work" / "tei"
        if args.grobid_backend == "local":
            fulltext.run_local_grobid(pdf_dir, tei_dir, args.grobid_url)
        else:
            fulltext.run_my_grobid(pdf_dir, tei_dir)
    elif args.stage == "extract":
        stage_extract(
            eligible_rows=eligible_rows, pairs=_load_csv(args.baseline_dir / "baseline_pairs.csv"),
            out_dir=args.out_dir, cutoff_utc=cutoff_utc, mailto=mailto,
            require_reviewed=args.require_reviewed, skip_doi_augment=args.skip_doi_augment,
        )
    elif args.stage == "build-drop-review":
        stage_build_drop_review(baseline_dir=args.baseline_dir, out_dir=args.out_dir)


if __name__ == "__main__":
    main()
