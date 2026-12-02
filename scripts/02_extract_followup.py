#!/usr/bin/env python3
"""Follow-up data harvest and reference extraction for FLoRA-Notify (run on 8 March 2027).

Cutoff date is frozen in ``config/analysis_config.json`` (2027-03-07T23:59:59Z, Protocol §3.3).

Three resumable, strictly local stages (zero writes to production DynamoDB/S3, zero email):
  1. ``--stage metadata``
       - Queries OSF API for all public versions & withdrawal status of each eligible preprint.
       - Checks linked publication DOI on OSF via Crossref, and queries Crossref by title.
       - Writes raw cached JSON under ``<out-dir>/cache/metadata/`` and generates a **blinded**
         (no arm / cluster columns) VoR & postprint review sheet:
         ``<out-dir>/manual_review_vor_blinded.csv``.
  2. ``--stage extract``
       - Reads confirmed decisions from ``manual_review_vor_blinded.csv``.
       - Applies the locked version hierarchy (postprint exclusion -> withdrawal exclusion ->
         confirmed VoR -> updated OSF preprint -> confirmed unchanged).
       - Extracts references from confirmed VoRs (manual PDF -> Unpaywall OA PDF -> Crossref
         deposited references) or updated OSF preprints (PDF/DOCX -> GROBID TEI), then runs
         local-cache Protocol §7.1 DOI augmentation (Crossref + OpenAlex + Handle API).
       - Writes ``<out-dir>/followup_documents.csv`` and ``<out-dir>/followup_references.csv``
         (plus ``followup_fallback_references.csv`` for VoR-inaccessible sensitivity).
  3. ``--stage build-drop-review``
       - Identifies every frozen baseline target original that appears absent in a parsed follow-up
         bibliography, screens it against unresolved raw citations, and writes a **blinded**
         adjudication sheet: ``<out-dir>/manual_review_drops_blinded.csv``.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import random
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import requests
from dotenv import load_dotenv
from rapidfuzz import fuzz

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
from flora_analysis.followup_logic import (  # noqa: E402
    bibliography_completeness_ok,
    classify_followup_document,
    find_fuzzy_citation_match,
)

DEFAULT_NOTIFIER_ENV = REPO_ROOT.parent / "flora_preprint_notifier" / ".env"
OSF_API_BASE = "https://api.osf.io/v2"
CROSSREF_API_BASE = "https://api.crossref.org/works"
UNPAYWALL_API_BASE = "https://api.unpaywall.org/v2"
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


def _grobid_is_alive(grobid_url: str) -> bool:
    if not grobid_url:
        return False
    try:
        resp = requests.get(grobid_url.rstrip("/") + "/api/isalive", timeout=6)
        return resp.status_code == 200 and "true" in resp.text.lower()
    except requests.RequestException:
        return False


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

    v_status, v_data, _ = _get_json_with_retry(
        session,
        f"{OSF_API_BASE}/preprints/{base_osf_id}/versions/",
        params={"page[size]": 50},
    )
    if v_status == 200 and isinstance(v_data, Mapping):
        for item in v_data.get("data") or []:
            rec = _extract_osf_version_record(item)
            if rec["osf_id"]:
                versions_by_id[rec["osf_id"]] = rec

    out["osf_check_ok"] = True
    out["versions"] = sorted(versions_by_id.values(), key=lambda x: x.get("date_created") or "")
    out["whole_preprint_withdrawn"] = bool(out["versions"]) and all(v.get("is_withdrawn") for v in out["versions"])
    return out


def fetch_crossref_vor_candidates(
    session: requests.Session,
    *,
    linked_doi: str,
    title: str,
    baseline_preprint_doi: str,
) -> Dict[str, Any]:
    """Query Crossref for linked DOI metadata and title-search VoR candidates."""
    out: Dict[str, Any] = {
        "checked_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "crossref_check_ok": False,
        "linked_doi_record": None,
        "search_candidates": [],
        "error": "",
    }
    if linked_doi and "osf.io/" not in linked_doi and "zenodo." not in linked_doi:
        st, data, err = _get_json_with_retry(session, f"{CROSSREF_API_BASE}/{linked_doi}")
        if st == 200 and isinstance(data, Mapping) and isinstance(data.get("message"), Mapping):
            msg = data["message"]
            earliest, field = earliest_crossref_public_date(msg)
            out["linked_doi_record"] = {
                "doi": normalize_doi(msg.get("DOI") or linked_doi),
                "title": " ".join((msg.get("title") or [""])[0].split()) if isinstance(msg.get("title"), list) and msg.get("title") else "",
                "authors_short": "; ".join(
                    f"{a.get('family', '')}".strip()
                    for a in (msg.get("author") or [])[:4]
                    if isinstance(a, Mapping) and a.get("family")
                ),
                "type": str(msg.get("type") or ""),
                "container_title": (msg.get("container-title") or [""])[0] if isinstance(msg.get("container-title"), list) and msg.get("container-title") else "",
                "earliest_public_date": earliest.isoformat() if earliest else "",
                "earliest_date_field": field,
                "reference_count": int(msg.get("reference-count") or len(msg.get("reference") or [])),
                "has_crossref_references": bool(msg.get("reference")),
            }
        elif st == 0:
            out["error"] = f"linked_doi lookup failed: {err}"
            return out

    if title:
        st, data, err = _get_json_with_retry(
            session,
            CROSSREF_API_BASE,
            params={
                "query.title": title,
                "filter": "type:journal-article,type:book-chapter,type:proceedings-article",
                "rows": 5,
            },
        )
        if st != 200 or not isinstance(data, Mapping):
            out["error"] = f"title search failed: {err or st}"
            return out
        items = (data.get("message") or {}).get("items") or []
        norm_title = " ".join(title.lower().split())
        for msg in items:
            cand_doi = normalize_doi(msg.get("DOI"))
            if not cand_doi or cand_doi == baseline_preprint_doi or "osf.io/" in cand_doi:
                continue
            # Filter out journal supplemental material companion DOIs (.supp)
            if cand_doi.endswith(".supp") or "/supp" in cand_doi:
                continue
            cand_title = " ".join((msg.get("title") or [""])[0].split()) if isinstance(msg.get("title"), list) and msg.get("title") else ""
            if cand_title.lower().startswith("supplemental material for "):
                continue
            norm_cand = cand_title.lower()
            sim_set = float(fuzz.token_set_ratio(norm_title, norm_cand)) if cand_title else 0.0
            sim_sort = float(fuzz.token_sort_ratio(norm_title, norm_cand)) if cand_title else 0.0
            # Guard against short 2-word book chapters inflating token_set_ratio to 100
            len_ratio = (len(norm_cand) / max(1, len(norm_title))) if norm_title else 0.0
            if not (sim_sort >= 72.0 or (sim_set >= 85.0 and len_ratio >= 0.55)):
                continue
            earliest, field = earliest_crossref_public_date(msg)
            # Filter out unrelated historical book chapters published before 2022 unless near-exact title
            if earliest is not None and earliest.year < 2022 and sim_sort < 90.0:
                continue
            authors_short = "; ".join(
                f"{a.get('family', '')}".strip()
                for a in (msg.get("author") or [])[:4]
                if isinstance(a, Mapping) and a.get("family")
            )
            out["search_candidates"].append(
                {
                    "doi": cand_doi,
                    "title": cand_title,
                    "title_similarity": round(sim_sort, 1),
                    "title_token_set_similarity": round(sim_set, 1),
                    "authors_short": authors_short,
                    "type": str(msg.get("type") or ""),
                    "container_title": (msg.get("container-title") or [""])[0] if isinstance(msg.get("container-title"), list) and msg.get("container-title") else "",
                    "earliest_public_date": earliest.isoformat() if earliest else "",
                    "earliest_date_field": field,
                    "reference_count": int(msg.get("reference-count") or len(msg.get("reference") or [])),
                }
            )
    out["crossref_check_ok"] = True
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


def run_grobid_on_pdf(pdf_path: Path, tei_out: Path, grobid_url: str) -> bool:
    """Submit a local PDF to GROBID ``processFulltextDocument``."""
    endpoint = grobid_url.rstrip("/") + "/api/processFulltextDocument"
    try:
        with pdf_path.open("rb") as fh:
            resp = requests.post(
                endpoint,
                files={"input": (pdf_path.name, fh, "application/pdf")},
                data={"includeRawCitations": "1"},
                timeout=180,
            )
    except requests.RequestException:
        return False
    if resp.status_code != 200 or not resp.text.strip():
        return False
    tei_out.parent.mkdir(parents=True, exist_ok=True)
    tei_out.write_text(resp.text, encoding="utf-8")
    return True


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
        need_cr = payload is None or not bool((payload.get("crossref") or {}).get("crossref_check_ok"))
        if need_osf or need_cr:
            sess = _session(mailto=mailto, osf_token=osf_token)
            osf_meta = fetch_osf_preprint_history(sess, base_id, oid) if need_osf else payload["osf"]
            linked_doi = normalize_doi(row.get("baseline_pub_doi"))
            for v in reversed(osf_meta.get("versions") or []):
                if v.get("linked_doi") and "osf.io/" not in v["linked_doi"]:
                    linked_doi = v["linked_doi"]
                    break
            cr_meta = (
                fetch_crossref_vor_candidates(
                    sess,
                    linked_doi=linked_doi,
                    title=row.get("title", ""),
                    baseline_preprint_doi=normalize_doi(row.get("baseline_preprint_doi")),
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
        oid = row["osf_id"]
        base_id = row["base_osf_id"]
        _, payload = results_by_id[oid]
        base_surnames = {
            s.strip().lower()
            for s in str(row.get("baseline_author_surnames") or "").split(";")
            if s.strip()
        }

        cr = payload["crossref"]
        linked_rec = cr.get("linked_doi_record")
        candidates = []
        if linked_rec:
            candidates.append(("osf_linked_doi", linked_rec))
        for c in cr.get("search_candidates") or []:
            if linked_rec and c["doi"] == linked_rec["doi"]:
                continue
            cand_surnames = {
                s.strip().lower()
                for s in str(c.get("authors_short") or "").split(";")
                if s.strip()
            }
            # When baseline author surnames are known, require >=1 surname overlap OR >=92% title match
            if base_surnames and cand_surnames and not (base_surnames & cand_surnames) and float(c.get("title_similarity") or 0) < 92.0:
                continue
            candidates.append(("crossref_title_search", c))

        for source, cand in candidates:
            # Deliberately OMIT arm and cluster_id for blinded verification!
            review_rows.append(
                {
                    "osf_id": oid,
                    "base_osf_id": base_id,
                    "baseline_date_created": row.get("date_created", "")[:10],
                    "baseline_title": row.get("title", ""),
                    "candidate_source": source,
                    "candidate_doi": cand.get("doi", ""),
                    "candidate_title": cand.get("title", ""),
                    "candidate_authors": cand.get("authors_short", ""),
                    "title_similarity": cand.get("title_similarity", 100.0 if source == "osf_linked_doi" else ""),
                    "container_title": cand.get("container_title", ""),
                    "earliest_public_date": cand.get("earliest_public_date", ""),
                    "earliest_date_field": cand.get("earliest_date_field", ""),
                    "reviewer_decision": "",  # Fill: confirmed_vor | confirmed_postprint | not_same_paper
                    "reviewer_earliest_date_override": "",
                    "reviewer_notes": "",
                }
            )

    review_path = out_dir / "manual_review_vor_blinded.csv"
    existing_rev = _load_csv(review_path) if review_path.exists() else []
    if not existing_rev:
        _write_csv(
            review_path,
            [
                "osf_id", "base_osf_id", "baseline_date_created", "baseline_title",
                "candidate_source", "candidate_doi", "candidate_title", "candidate_authors",
                "title_similarity", "container_title", "earliest_public_date", "earliest_date_field",
                "reviewer_decision", "reviewer_earliest_date_override", "reviewer_notes",
            ],
            review_rows,
        )
        print(f"[metadata] Wrote blinded VoR/postprint review queue ({len(review_rows)} candidates) -> {review_path}")
    else:
        print(f"[metadata] Preserved existing {review_path} (delete/rename to regenerate)")


def _download_file(session: requests.Session, url: str, dest: Path) -> Tuple[bool, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 1000:
        return True, hashlib.sha256(dest.read_bytes()).hexdigest()
    try:
        with session.get(url, stream=True, timeout=60) as resp:
            if resp.status_code != 200:
                return False, ""
            h = hashlib.sha256()
            with dest.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)
                        h.update(chunk)
        return True, h.hexdigest()
    except requests.RequestException:
        return False, ""


def _convert_docx_to_pdf(docx_path: Path, pdf_out: Path) -> bool:
    try:
        subprocess.run(
            ["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(pdf_out.parent), str(docx_path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=90,
        )
        expected = pdf_out.parent / (docx_path.stem + ".pdf")
        if expected.exists():
            if expected != pdf_out:
                expected.rename(pdf_out)
            return True
    except Exception:
        return False
    return False


def _try_extract_vor_references(
    *,
    session: requests.Session,
    osf_id: str,
    vor_doi: str,
    manual_pdfs_dir: Path,
    work_dir: Path,
    grobid_url: str,
    grobid_alive: bool,
    mailto: str,
    augmenter: Optional[LocalDoiAugmenter],
) -> Tuple[bool, str, List[Dict[str, Any]], str]:
    """Attempt VoR reference extraction: manual PDF -> Unpaywall OA PDF -> Crossref ref deposit."""
    tei_out = work_dir / "tei" / f"{osf_id}__vor.tei.xml"
    manual_pdf = manual_pdfs_dir / f"{osf_id}.pdf"
    if not manual_pdf.exists():
        alt_pdf = manual_pdfs_dir / f"{vor_doi.replace('/', '_')}.pdf"
        if alt_pdf.exists():
            manual_pdf = alt_pdf

    pdf_to_parse: Optional[Path] = manual_pdf if manual_pdf.exists() else None
    source_used = "manual_pdf" if pdf_to_parse else ""
    doc_hash = ""

    if pdf_to_parse is None and mailto and grobid_alive:
        st, up, _ = _get_json_with_retry(
            session, f"{UNPAYWALL_API_BASE}/{vor_doi}", params={"email": mailto}
        )
        if st == 200 and isinstance(up, Mapping):
            best = up.get("best_oa_location") or {}
            oa_pdf_url = str(best.get("url_for_pdf") or "")
            if oa_pdf_url:
                dl_path = work_dir / "pdfs" / f"{osf_id}__vor.pdf"
                ok, doc_hash = _download_file(session, oa_pdf_url, dl_path)
                if ok and dl_path.stat().st_size > 2000:
                    pdf_to_parse = dl_path
                    source_used = "unpaywall_oa_pdf"

    if pdf_to_parse is not None and (tei_out.exists() or grobid_alive):
        if not doc_hash:
            doc_hash = hashlib.sha256(pdf_to_parse.read_bytes()).hexdigest()
        if tei_out.exists() or run_grobid_on_pdf(pdf_to_parse, tei_out, grobid_url):
            refs = parse_tei_references_xml(tei_out)
            if refs:
                if augmenter is not None:
                    refs = augmenter.augment_references(refs)
                return True, source_used, refs, doc_hash

    # Crossref deposited structured references (publisher-supplied reference list)
    st, cr, _ = _get_json_with_retry(session, f"{CROSSREF_API_BASE}/{vor_doi}")
    if st == 200 and isinstance(cr, Mapping):
        cr_refs = (cr.get("message") or {}).get("reference") or []
        if cr_refs:
            parsed_refs: List[Dict[str, Any]] = []
            for idx, r in enumerate(cr_refs, start=1):
                author = str(r.get("author") or "").strip()
                parsed_refs.append(
                    {
                        "ref_id": f"cr{idx}",
                        "doi": normalize_doi(r.get("DOI")),
                        "doi_source": "crossref_deposit" if r.get("DOI") else "",
                        "title": str(r.get("article-title") or r.get("volume-title") or ""),
                        "journal": str(r.get("journal-title") or ""),
                        "authors": [author] if author else [],
                        "year": str(r.get("year") or ""),
                        "raw_citation": str(r.get("unstructured") or ""),
                    }
                )
            if augmenter is not None:
                parsed_refs = augmenter.augment_references(parsed_refs)
            return True, "crossref_reference_deposit", parsed_refs, doc_hash

    return False, "inaccessible", [], doc_hash


def _try_extract_osf_version_references(
    *,
    session: requests.Session,
    osf_version: Mapping[str, Any],
    work_dir: Path,
    grobid_url: str,
    grobid_alive: bool,
    augmenter: Optional[LocalDoiAugmenter],
) -> Tuple[bool, List[Dict[str, Any]], str]:
    vid = str(osf_version.get("osf_id") or "")
    pf_api = str(osf_version.get("primary_file_api_url") or "")
    tei_out = work_dir / "tei" / f"{vid}.tei.xml"
    if not vid:
        return False, [], ""
    if not tei_out.exists() and (not pf_api or not grobid_alive):
        return False, [], ""

    doc_hash = ""
    if not tei_out.exists():
        st, fdata, _ = _get_json_with_retry(session, pf_api)
        if st != 200 or not isinstance(fdata, Mapping):
            return False, [], ""
        attrs = (fdata.get("data") or {}).get("attributes") or {}
        dl_url = str(((fdata.get("data") or {}).get("links") or {}).get("download") or "")
        fname = str(attrs.get("name") or f"{vid}.pdf")
        if not dl_url:
            return False, [], ""
        raw_dest = work_dir / "pdfs" / f"{vid}_{Path(fname).name}"
        ok, doc_hash = _download_file(session, dl_url, raw_dest)
        if not ok:
            return False, [], ""
        pdf_path = raw_dest
        if raw_dest.suffix.lower() in {".docx", ".doc"}:
            pdf_out = work_dir / "pdfs" / f"{vid}.pdf"
            if not _convert_docx_to_pdf(raw_dest, pdf_out):
                return False, [], doc_hash
            pdf_path = pdf_out
        if not run_grobid_on_pdf(pdf_path, tei_out, grobid_url):
            return False, [], doc_hash

    refs = parse_tei_references_xml(tei_out)
    if not refs:
        return False, [], doc_hash
    if augmenter is not None:
        refs = augmenter.augment_references(refs)
    return True, refs, doc_hash


def stage_extract(
    *,
    eligible_rows: Sequence[Mapping[str, str]],
    out_dir: Path,
    cutoff_utc: dt.datetime,
    mailto: str,
    osf_token: str,
    grobid_url: str,
    require_reviewed: bool,
    skip_doi_augment: bool,
) -> None:
    cache_dir = out_dir / "cache" / "metadata"
    manual_pdfs_dir = out_dir / "manual_pdfs"
    work_dir = out_dir / "work"
    session = _session(mailto=mailto, osf_token=osf_token)

    grobid_alive = _grobid_is_alive(grobid_url)
    print(f"[extract] GROBID ({grobid_url or 'unset'}) alive={grobid_alive}; doi_augment={not skip_doi_augment}")

    augmenter = (
        None
        if skip_doi_augment
        else LocalDoiAugmenter(cache_path=out_dir / "cache" / "api_cache.sqlite", mailto=mailto)
    )

    review_path = out_dir / "manual_review_vor_blinded.csv"
    review_rows = _load_csv(review_path)
    unreviewed = [r for r in review_rows if not str(r.get("reviewer_decision") or "").strip()]
    if require_reviewed and unreviewed:
        raise SystemExit(
            f"Refusing --require-reviewed: {len(unreviewed)} rows in {review_path} lack reviewer_decision."
        )

    confirmed_by_osf: Dict[str, Dict[str, str]] = {}
    for r in review_rows:
        dec = str(r.get("reviewer_decision") or "").strip().lower()
        if dec in {"confirmed_vor", "confirmed_postprint"}:
            confirmed_by_osf[r["osf_id"]] = r

    doc_rows: List[Dict[str, Any]] = []
    ref_rows: List[Dict[str, Any]] = []
    fallback_ref_rows: List[Dict[str, Any]] = []

    extracted_cache_dir = out_dir / "cache" / "extracted_refs"
    extracted_cache_dir.mkdir(parents=True, exist_ok=True)

    try:
        for idx, row in enumerate(eligible_rows, start=1):
            oid = row["osf_id"]
            base_id = row["base_osf_id"]
            baseline_refs_n = int(row.get("total_references") or 0)
            cache_path = cache_dir / f"{oid}.json"
            if not cache_path.exists():
                doc_rows.append(
                    {
                        "osf_id": oid,
                        "base_osf_id": base_id,
                        "followup_status": "metadata_check_failed",
                        "selected_source": "none",
                        "selected_osf_id": "",
                        "selected_doi": "",
                        "selected_public_date": "",
                        "retrieval_method": "",
                        "document_sha256": "",
                        "followup_ref_count": 0,
                        "bibliography_complete": False,
                        "fallback_preprint_status": "",
                        "fallback_preprint_osf_id": "",
                        "fallback_ref_count": 0,
                        "selection_reason": "Metadata cache missing; run --stage metadata first",
                    }
                )
                continue

            meta = json.loads(cache_path.read_text(encoding="utf-8"))
            osf_meta = meta["osf"]
            cr_meta = meta["crossref"]
            versions = osf_meta.get("versions") or []
            versions_by_id = {v["osf_id"]: v for v in versions}

            rev = confirmed_by_osf.get(oid)
            vor_doi = normalize_doi(rev["candidate_doi"]) if rev else ""
            vor_date = (rev.get("reviewer_earliest_date_override") or rev.get("earliest_public_date") or "") if rev else ""

            probe = classify_followup_document(
                baseline_osf_id=oid,
                baseline_date_created=row.get("date_created", ""),
                baseline_file_sha256="",
                cutoff_utc=cutoff_utc,
                osf_check_ok=bool(osf_meta.get("osf_check_ok")),
                osf_whole_preprint_withdrawn=bool(osf_meta.get("whole_preprint_withdrawn")),
                osf_versions=versions,
                crossref_check_ok=bool(cr_meta.get("crossref_check_ok")),
                confirmed_vor_doi=vor_doi,
                confirmed_vor_earliest_date=vor_date,
                vor_parse_ok=True,
                updated_preprint_parse_ok=True,
            )

            vor_parse_ok: Optional[bool] = None
            upd_parse_ok: Optional[bool] = None
            retrieval_method = ""
            doc_hash = ""
            selected_refs: List[Dict[str, Any]] = []
            fb_status = ""
            fb_refs: List[Dict[str, Any]] = []

            ref_cache_file = extracted_cache_dir / f"{oid}__{probe.followup_status}.json"
            if probe.followup_status == "version_of_record":
                if ref_cache_file.exists():
                    cached_ex = json.loads(ref_cache_file.read_text(encoding="utf-8"))
                    ok, method, refs, doc_hash = (
                        bool(cached_ex.get("ok")),
                        str(cached_ex.get("method") or ""),
                        list(cached_ex.get("refs") or []),
                        str(cached_ex.get("doc_hash") or ""),
                    )
                else:
                    ok, method, refs, doc_hash = _try_extract_vor_references(
                        session=session,
                        osf_id=oid,
                        vor_doi=vor_doi,
                        manual_pdfs_dir=manual_pdfs_dir,
                        work_dir=work_dir,
                        grobid_url=grobid_url,
                        grobid_alive=grobid_alive,
                        mailto=mailto,
                        augmenter=augmenter,
                    )
                    if ok:
                        ref_cache_file.write_text(
                            json.dumps({"ok": ok, "method": method, "doc_hash": doc_hash, "refs": refs}) + "\n",
                            encoding="utf-8",
                        )
                vor_parse_ok = ok and bibliography_completeness_ok(
                    baseline_ref_count=baseline_refs_n, followup_ref_count=len(refs)
                )
                retrieval_method = method
                if vor_parse_ok:
                    selected_refs = refs
                elif probe.fallback_preprint_osf_id and probe.fallback_preprint_osf_id in versions_by_id:
                    fb_ok, fb_r, _ = _try_extract_osf_version_references(
                        session=session,
                        osf_version=versions_by_id[probe.fallback_preprint_osf_id],
                        work_dir=work_dir,
                        grobid_url=grobid_url,
                        grobid_alive=grobid_alive,
                        augmenter=augmenter,
                    )
                    if fb_ok and bibliography_completeness_ok(baseline_ref_count=baseline_refs_n, followup_ref_count=len(fb_r)):
                        fb_status = "updated_preprint_parsed"
                        fb_refs = fb_r
                    else:
                        fb_status = "updated_preprint_parse_failed"

            elif probe.followup_status == "updated_preprint" and probe.selected_osf_id in versions_by_id:
                if ref_cache_file.exists():
                    cached_ex = json.loads(ref_cache_file.read_text(encoding="utf-8"))
                    ok, refs, doc_hash = (
                        bool(cached_ex.get("ok")),
                        list(cached_ex.get("refs") or []),
                        str(cached_ex.get("doc_hash") or ""),
                    )
                else:
                    ok, refs, doc_hash = _try_extract_osf_version_references(
                        session=session,
                        osf_version=versions_by_id[probe.selected_osf_id],
                        work_dir=work_dir,
                        grobid_url=grobid_url,
                        grobid_alive=grobid_alive,
                        augmenter=augmenter,
                    )
                    if ok:
                        ref_cache_file.write_text(
                            json.dumps({"ok": ok, "doc_hash": doc_hash, "refs": refs}) + "\n",
                            encoding="utf-8",
                        )
                upd_parse_ok = ok and bibliography_completeness_ok(
                    baseline_ref_count=baseline_refs_n, followup_ref_count=len(refs)
                )
                retrieval_method = "osf_grobid" if upd_parse_ok else ("grobid_unavailable" if not grobid_alive else "osf_parse_failed")
                if upd_parse_ok:
                    selected_refs = refs

            if idx % 10 == 0 or idx == len(eligible_rows):
                print(f"  [extract] Processed {idx}/{len(eligible_rows)} preprints (refs so far={len(ref_rows)})")

            final = classify_followup_document(
                baseline_osf_id=oid,
                baseline_date_created=row.get("date_created", ""),
                baseline_file_sha256="",
                cutoff_utc=cutoff_utc,
                osf_check_ok=bool(osf_meta.get("osf_check_ok")),
                osf_whole_preprint_withdrawn=bool(osf_meta.get("whole_preprint_withdrawn")),
                osf_versions=versions,
                crossref_check_ok=bool(cr_meta.get("crossref_check_ok")),
                confirmed_vor_doi=vor_doi,
                confirmed_vor_earliest_date=vor_date,
                vor_parse_ok=vor_parse_ok,
                updated_preprint_parse_ok=upd_parse_ok,
            )

            bib_ok = (
                final.followup_status == "confirmed_unchanged"
                or bibliography_completeness_ok(baseline_ref_count=baseline_refs_n, followup_ref_count=len(selected_refs))
            )

            doc_rows.append(
                {
                    "osf_id": oid,
                    "base_osf_id": base_id,
                    "followup_status": final.followup_status,
                    "selected_source": final.selected_source,
                    "selected_osf_id": final.selected_osf_id,
                    "selected_doi": final.selected_doi,
                    "selected_public_date": final.selected_public_date,
                    "retrieval_method": retrieval_method,
                    "document_sha256": doc_hash,
                    "followup_ref_count": len(selected_refs),
                    "bibliography_complete": bib_ok,
                    "fallback_preprint_status": fb_status,
                    "fallback_preprint_osf_id": final.fallback_preprint_osf_id,
                    "fallback_ref_count": len(fb_refs),
                    "selection_reason": final.selection_reason,
                }
            )

            for r in selected_refs:
                ref_rows.append({"osf_id": oid, "base_osf_id": base_id, "phase": "followup", **r})
            for r in fb_refs:
                fallback_ref_rows.append({"osf_id": oid, "base_osf_id": base_id, "phase": "followup_fallback", **r})
    finally:
        if augmenter is not None:
            augmenter.close()

    _write_csv(
        out_dir / "followup_documents.csv",
        [
            "osf_id", "base_osf_id", "followup_status", "selected_source", "selected_osf_id",
            "selected_doi", "selected_public_date", "retrieval_method", "document_sha256",
            "followup_ref_count", "bibliography_complete", "fallback_preprint_status",
            "fallback_preprint_osf_id", "fallback_ref_count", "selection_reason",
        ],
        doc_rows,
    )
    ref_fields = ["osf_id", "base_osf_id", "phase", "ref_id", "doi", "doi_source", "title", "journal", "year", "raw_citation"]
    _write_csv(out_dir / "followup_references.csv", ref_fields, ref_rows)
    _write_csv(out_dir / "followup_fallback_references.csv", ref_fields, fallback_ref_rows)
    print(f"[extract] Wrote {len(doc_rows)} followup_documents and {len(ref_rows)} followup_references to {out_dir}")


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
    parser.add_argument("--stage", required=True, choices=["metadata", "extract", "build-drop-review"])
    parser.add_argument("--env-file", type=Path, default=DEFAULT_NOTIFIER_ENV)
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "config" / "analysis_config.json")
    parser.add_argument("--baseline-dir", type=Path, default=REPO_ROOT / "data" / "baseline")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "data" / "followup")
    parser.add_argument("--grobid-url", type=str, default="", help="Override GROBID URL (default: localhost:8070 or env GROBID_URL)")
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
    grobid_url = args.grobid_url or os.getenv("GROBID_URL", "http://localhost:8070")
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
    elif args.stage == "extract":
        stage_extract(
            eligible_rows=eligible_rows,
            out_dir=args.out_dir,
            cutoff_utc=cutoff_utc,
            mailto=mailto,
            osf_token=osf_token,
            grobid_url=grobid_url,
            require_reviewed=args.require_reviewed,
            skip_doi_augment=args.skip_doi_augment,
        )
    elif args.stage == "build-drop-review":
        stage_build_drop_review(baseline_dir=args.baseline_dir, out_dir=args.out_dir)


if __name__ == "__main__":
    main()
