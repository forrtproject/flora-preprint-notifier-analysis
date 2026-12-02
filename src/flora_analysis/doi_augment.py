"""Local-cache DOI augmentation matching Protocol §7.1 (zero DynamoDB side effects).

Implements the six-step reference-to-DOI resolution pipeline:
  1. Initial DOI validation (reconcile TEI DOI vs raw-citation regex DOIs; verify via doi.org Handle API)
  2. Eligibility screening (require 4-digit year or manuscript status indicator)
  3. Multi-source search (Crossref raw biblio, Crossref structured, OpenAlex title+year / title-only)
  4. Candidate filtering (year ±1, ≥1 author token overlap, title token_set_ratio ≥ 90)
  5. Weighted scoring (60% title, 20% year, 10% journal, 10% author, subset penalty, threshold 70, APA tie-break)
  6. Unparsed reference fallback (Crossref raw biblio + APA ordered token coverage ≥ 60)

All HTTP responses are cached in a local SQLite database so reruns are fast and deterministic.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import requests
from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein

from .common import normalize_doi

RAW_DOI_RE = re.compile(r"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?(10\.\d{4,9}/[^\s\"'<>\]\)]+)", re.IGNORECASE)
YEAR_RE = re.compile(r"\b(1[89]\d{2}|20[0-3]\d)\b")
STATUS_RE = re.compile(r"\b(in\s+press|under\s+review|n\.d\.|in\s+preparation|accepted|forthcoming)\b", re.IGNORECASE)


def _ascii_norm(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[^a-zA-Z0-9\s]", " ", norm.lower())
    return " ".join(norm.split())


def extract_raw_dois(raw_citation: str) -> List[str]:
    """Extract unique normalized DOIs appearing literally inside a raw citation string."""
    seen: set[str] = set()
    out: List[str] = []
    for m in RAW_DOI_RE.finditer(raw_citation or ""):
        cand = normalize_doi(m.group(1))
        if cand and "/" in cand and cand not in seen:
            seen.add(cand)
            out.append(cand)
    return out


def raw_citation_passes_screen(raw_citation: str, year: Optional[int] = None) -> bool:
    """Protocol §7.1.2 eligibility screen: 4-digit year or status indicator."""
    if year is not None and 1800 <= year <= 2039:
        return True
    text = (raw_citation or "").strip()
    if not text:
        return False
    return bool(YEAR_RE.search(text) or STATUS_RE.search(text))


def extract_year(raw_citation: str, parsed_year: Any = None) -> Optional[int]:
    if parsed_year is not None:
        m = YEAR_RE.search(str(parsed_year))
        if m:
            return int(m.group(1))
    m = YEAR_RE.search(raw_citation or "")
    return int(m.group(1)) if m else None


def could_be_same_title(a: str, b: str) -> bool:
    """Generous on purpose: punctuation varies between registries, and acceptance needs 90 later on."""
    spaced = [" ".join(re.sub(r"[^\w]+", " ", x.lower()).split()) for x in (a, b)]
    joined = [_ascii_norm(x) for x in (a, b)]
    return max(fuzz.token_set_ratio(*spaced), fuzz.token_set_ratio(*joined)) >= 65


class LocalSqliteCache:
    """Thread-safe local SQLite JSON cache for HTTP API lookups."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS api_cache (k TEXT PRIMARY KEY, v TEXT NOT NULL, ts REAL NOT NULL)"
        )
        self._conn.commit()

    def get(self, key: str) -> Tuple[bool, Any]:
        with self._lock:
            row = self._conn.execute("SELECT v FROM api_cache WHERE k = ?", (key,)).fetchone()
        if row is None:
            return False, None
        return True, json.loads(row[0])

    def put(self, key: str, value: Any) -> None:
        payload = json.dumps(value)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO api_cache (k, v, ts) VALUES (?, ?, ?)",
                (key, payload, time.time()),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _make_key(namespace: str, payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{namespace}:{digest}"


class LocalDoiAugmenter:
    """Protocol §7.1 reference DOI validator and multi-source augmenter using local SQLite cache."""

    def __init__(self, *, cache_path: Path, mailto: str = "", timeout: int = 12) -> None:
        self.cache = LocalSqliteCache(cache_path)
        self.mailto = mailto.strip()
        self.timeout = timeout
        self._local = threading.local()
        self._crossref_slots = threading.Semaphore(3)  # Crossref's polite-pool concurrency limit
        self._openalex_key = os.getenv("OPENALEX_API_KEY", "")
        self.failed_lookups = 0  # outages and rate limits; callers must not treat these as "no DOI"

    def _failed(self) -> None:
        with self.cache._lock:
            self.failed_lookups += 1

    def _sess(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            ua = f"FLoRA-Notify-Analysis/0.1 (mailto:{self.mailto})" if self.mailto else "FLoRA-Notify-Analysis/0.1"
            s.headers.update({"User-Agent": ua})
            self._local.session = s
        return s

    def _get(self, url: str, **kw: Any) -> requests.Response:
        if "api.crossref.org" in url:
            with self._crossref_slots:
                return self._sess().get(url, timeout=self.timeout, **kw)
        return self._sess().get(url, timeout=self.timeout, **kw)

    def _get_json(self, url: str, *, params: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Any]:
        """Status 0 means the service could not be reached, refused us or stayed rate-limited."""
        for attempt in range(1, 7):
            wait = min(60.0, 1.5 * 2 ** (attempt - 1))
            try:
                resp = self._get(url, params=params, headers=headers)
                if resp.status_code == 200:
                    try:
                        return 200, resp.json()
                    except Exception:
                        return 200, resp.text
                if resp.status_code in (404, 410):
                    return resp.status_code, None
                if resp.status_code in (401, 403):
                    break
                if resp.status_code not in (429, 500, 502, 503, 504):
                    return resp.status_code, None
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = min(60.0, float(retry_after))
            except requests.RequestException:
                pass
            if attempt < 6:
                time.sleep(wait * (0.75 + 0.5 * random.random()))
        self._failed()
        return 0, None

    def doi_resolves(self, doi: str) -> bool:
        norm = normalize_doi(doi)
        if not norm:
            return False
        key = _make_key("handle_resolves", norm)
        hit, val = self.cache.get(key)
        if hit:
            return bool(val)
        status, data = self._get_json(f"https://doi.org/api/handles/{norm}")
        ok = False
        if status == 200 and isinstance(data, Mapping):
            ok = int(data.get("responseCode", 0)) == 1
        elif status == 0:
            # Transient network outage: don't cache false negative
            return False
        self.cache.put(key, ok)
        return ok

    def fetch_apa_citation(self, doi: str) -> str:
        norm = normalize_doi(doi)
        if not norm:
            return ""
        key = _make_key("apa_csl", norm)
        hit, val = self.cache.get(key)
        if hit:
            return str(val or "")
        for attempt in range(1, 5):
            try:
                resp = self._get(f"https://doi.org/{norm}", headers={"Accept": "text/x-bibliography; style=apa"})
                if resp.status_code == 200 or 400 <= resp.status_code < 500 and resp.status_code not in (401, 403, 408, 429):
                    apa = " ".join(resp.text.split()) if resp.status_code == 200 else ""
                    self.cache.put(key, apa)
                    return apa
            except requests.RequestException:
                pass
            if attempt < 4:
                time.sleep(1.5 * 2 ** (attempt - 1))
        self._failed()
        return ""

    def fetch_title(self, doi: str) -> str:
        """Registered title of any DOI ("" if none), across registration agencies."""
        norm = normalize_doi(doi)
        key = _make_key("csl_title", norm)
        hit, val = self.cache.get(key)
        if hit:
            return str(val or "")
        status, data = self._get_json(f"https://doi.org/{norm}", headers={"Accept": "application/vnd.citationstyles.csl+json"})
        title = data.get("title") if status == 200 and isinstance(data, Mapping) else ""
        title = str((title[0] if title else "") if isinstance(title, list) else title or "")
        if status:
            self.cache.put(key, title)
        return title

    def _query_crossref_biblio(self, raw_citation: str) -> List[Dict[str, Any]]:
        key = _make_key("cr_biblio", raw_citation.strip())
        hit, val = self.cache.get(key)
        if hit:
            return list(val or [])
        params: Dict[str, Any] = {"query.bibliographic": raw_citation[:1000], "rows": 5}
        if self.mailto:
            params["mailto"] = self.mailto
        status, data = self._get_json("https://api.crossref.org/works", params=params)
        items = (data.get("message") or {}).get("items") or [] if status == 200 and isinstance(data, Mapping) else []
        compact = [self._compact_crossref_item(x) for x in items]
        if status in (200, 404):
            self.cache.put(key, compact)
        return compact

    def _query_crossref_structured(
        self, *, title: str, year: Optional[int], journal: str, authors: Sequence[str]
    ) -> List[Dict[str, Any]]:
        first_author = authors[0] if authors else ""
        key = _make_key("cr_struct", {"t": title, "y": year, "j": journal, "a": first_author})
        hit, val = self.cache.get(key)
        if hit:
            return list(val or [])
        params: Dict[str, Any] = {"query.title": title[:500], "rows": 5}
        if first_author:
            params["query.author"] = first_author[:100]
        if journal:
            params["query.container-title"] = journal[:200]
        if self.mailto:
            params["mailto"] = self.mailto
        status, data = self._get_json("https://api.crossref.org/works", params=params)
        items = (data.get("message") or {}).get("items") or [] if status == 200 and isinstance(data, Mapping) else []
        compact = [self._compact_crossref_item(x) for x in items]
        if status in (200, 404):
            self.cache.put(key, compact)
        return compact

    def _query_openalex(self, *, title: str, year: Optional[int]) -> List[Dict[str, Any]]:
        clean_title = re.sub(r"[,:|]+", " ", title).strip()[:300]
        if not clean_title:
            return []
        for use_year in ([year, None] if year else [None]):
            key = _make_key("oa_title", {"t": clean_title, "y": use_year})
            hit, val = self.cache.get(key)
            if hit:
                if val:
                    return list(val)
                continue
            filt = f"title.search:{clean_title}"
            if use_year:
                filt += f",publication_year:{use_year - 1}-{use_year + 1}"
            params: Dict[str, Any] = {"filter": filt, "per-page": 5}
            if self.mailto:
                params["mailto"] = self.mailto
            if self._openalex_key:
                params["api_key"] = self._openalex_key
            status, data = self._get_json("https://api.openalex.org/works", params=params)
            results = (data.get("results") or []) if status == 200 and isinstance(data, Mapping) else []
            compact = [self._compact_openalex_item(x) for x in results]
            if status in (200, 404):
                self.cache.put(key, compact)
            if compact:
                return compact
        return []

    @staticmethod
    def _compact_crossref_item(item: Mapping[str, Any]) -> Dict[str, Any]:
        titles = item.get("title") or []
        title = str(titles[0]) if isinstance(titles, list) and titles else ""
        containers = item.get("container-title") or []
        journal = str(containers[0]) if isinstance(containers, list) and containers else ""
        year = None
        for k in ("published-online", "published-print", "issued", "created"):
            dp = ((item.get(k) or {}).get("date-parts") or [[]])[0]
            if dp and dp[0]:
                try:
                    year = int(dp[0])
                    break
                except (TypeError, ValueError):
                    pass
        authors: List[str] = []
        for a in item.get("author") or []:
            if isinstance(a, Mapping):
                full = f"{a.get('given', '')} {a.get('family', '')}".strip()
                if full:
                    authors.append(full)
        return {
            "doi": normalize_doi(item.get("DOI")),
            "title": title,
            "journal": journal,
            "year": year,
            "authors": authors,
        }

    @staticmethod
    def _compact_openalex_item(item: Mapping[str, Any]) -> Dict[str, Any]:
        doi = normalize_doi(item.get("doi"))
        title = str(item.get("display_name") or item.get("title") or "")
        year = item.get("publication_year")
        try:
            year = int(year) if year is not None else None
        except (TypeError, ValueError):
            year = None
        src = ((item.get("primary_location") or {}).get("source") or {})
        journal = str(src.get("display_name") or "") if isinstance(src, Mapping) else ""
        authors = [
            str((au.get("author") or {}).get("display_name") or "").strip()
            for au in (item.get("authorships") or [])
            if isinstance(au, Mapping) and (au.get("author") or {}).get("display_name")
        ]
        return {"doi": doi, "title": title, "journal": journal, "year": year, "authors": authors}

    @staticmethod
    def _author_tokens(authors: Sequence[str]) -> set[str]:
        toks: set[str] = set()
        for a in authors:
            for tok in _ascii_norm(a).split():
                if len(tok) >= 2:
                    toks.add(tok)
        return toks

    def _score_parsed_candidates(
        self,
        *,
        title: str,
        year: Optional[int],
        journal: str,
        authors: Sequence[str],
        raw_citation: str,
        candidates: Sequence[Mapping[str, Any]],
    ) -> Tuple[str, str]:
        ref_title = _ascii_norm(title)
        ref_journal = _ascii_norm(journal)
        ref_auth = self._author_tokens(authors)

        best_by_doi: Dict[str, float] = {}
        for c in candidates:
            doi = normalize_doi(c.get("doi"))
            if not doi:
                continue
            cand_title = _ascii_norm(str(c.get("title") or ""))
            if not cand_title:
                continue

            # §7.1.4 filters
            cand_year = c.get("year")
            if year is not None and cand_year is not None and abs(int(cand_year) - year) > 1:
                continue
            cand_auth = self._author_tokens(c.get("authors") or [])
            if ref_auth and cand_auth and not (ref_auth & cand_auth):
                continue
            t_set = float(fuzz.token_set_ratio(ref_title, cand_title))
            if t_set < 90.0:
                continue

            # §7.1.5 weighted composite + subset penalty
            t_sort = float(fuzz.token_sort_ratio(ref_title, cand_title))
            subset_penalty = max(0.0, (t_set - t_sort) * 0.5) if len(cand_title) < 0.7 * len(ref_title) or len(ref_title) < 0.7 * len(cand_title) else 0.0
            title_score = max(0.0, t_set - subset_penalty)

            if year is not None and cand_year is not None:
                year_score = 100.0 if int(cand_year) == year else 75.0
            else:
                year_score = 50.0

            cand_journal = _ascii_norm(str(c.get("journal") or ""))
            journal_score = float(fuzz.token_set_ratio(ref_journal, cand_journal)) if (ref_journal and cand_journal) else 50.0

            if ref_auth and cand_auth:
                overlap = len(ref_auth & cand_auth) / max(1, min(len(ref_auth), len(cand_auth)))
                author_score = min(100.0, overlap * 100.0)
            else:
                author_score = 50.0

            total = 0.60 * title_score + 0.20 * year_score + 0.10 * journal_score + 0.10 * author_score
            if total > best_by_doi.get(doi, -1.0):
                best_by_doi[doi] = total

        if not best_by_doi:
            return "", ""

        ranked = sorted(best_by_doi.items(), key=lambda kv: -kv[1])
        top_doi, top_score = ranked[0]
        if top_score < 70.0:
            return "", ""

        # Tie-break within 1 point via APA Levenshtein distance (§7.1.5)
        tied = [doi for doi, sc in ranked if top_score - sc <= 1.0]
        if len(tied) == 1:
            return top_doi, "multi_method_parsed"

        if raw_citation:
            norm_raw = _ascii_norm(raw_citation)
            dists: List[Tuple[int, str]] = []
            for doi in tied[:4]:
                apa = self.fetch_apa_citation(doi)
                if apa:
                    dists.append((Levenshtein.distance(norm_raw, _ascii_norm(apa)), doi))
            if dists:
                dists.sort(key=lambda x: x[0])
                if len(dists) == 1 or dists[0][0] < dists[1][0]:
                    return dists[0][1], "multi_method_tiebreak"
        return "", "conflict"

    def _score_unparsed_candidates(self, *, raw_citation: str, candidates: Sequence[Mapping[str, Any]]) -> Tuple[str, str]:
        """Protocol §7.1.6: ordered token coverage of raw citation within APA citation >= 60%."""
        raw_tokens = [t for t in _ascii_norm(raw_citation).split() if len(t) >= 2]
        if len(raw_tokens) < 4:
            return "", ""
        best_doi = ""
        best_cov = 0.0
        seen: set[str] = set()
        for c in candidates:
            doi = normalize_doi(c.get("doi"))
            if not doi or doi in seen:
                continue
            seen.add(doi)
            apa = self.fetch_apa_citation(doi)
            if not apa:
                continue
            apa_tokens = _ascii_norm(apa).split()
            pos = 0
            matched = 0
            for tok in raw_tokens:
                try:
                    idx = apa_tokens.index(tok, pos)
                    matched += 1
                    pos = idx + 1
                except ValueError:
                    continue
            cov = 100.0 * matched / len(raw_tokens)
            if cov > best_cov:
                best_cov = cov
                best_doi = doi
        if best_cov >= 60.0 and best_doi:
            return best_doi, "multi_method_unparsed"
        return "", ""

    def resolve_reference(self, ref: Mapping[str, Any], target_titles: Optional[Sequence[str]] = None) -> Tuple[str, str]:
        """Return ``(resolved_doi, doi_source)`` for one parsed reference dict.

        OpenAlex title searches are metered. With ``target_titles`` they are limited to references
        whose title resembles one of them: a candidate needs a title match of at least 90 to be
        accepted below, so the other references could not resolve to a target anyway.
        """
        tei_doi = normalize_doi(ref.get("doi"))
        doi_src_in = str(ref.get("doi_source") or "").strip()
        # Publisher-deposited Crossref reference DOIs come straight from Crossref's registry
        if tei_doi and doi_src_in == "crossref_deposit":
            return tei_doi, "crossref_deposit"

        raw_citation = str(ref.get("raw_citation") or "").strip()
        raw_dois = extract_raw_dois(raw_citation)

        # Step 1: Initial DOI validation & TEI-vs-raw conflict reconciliation (§7.1.1)
        initial_doi = ""
        initial_src = ""
        if tei_doi and raw_dois:
            if tei_doi in raw_dois:
                initial_doi, initial_src = tei_doi, str(ref.get("doi_source") or "tei")
            elif len(raw_dois) == 1:
                initial_doi, initial_src = raw_dois[0], "raw_citation"
            else:
                initial_doi = ""  # ambiguous conflict -> discard and search
        elif tei_doi:
            initial_doi, initial_src = tei_doi, str(ref.get("doi_source") or "tei")
        elif len(raw_dois) == 1:
            initial_doi, initial_src = raw_dois[0], "raw_citation"

        if initial_doi and self.doi_resolves(initial_doi):
            return initial_doi, initial_src

        # Step 2: Eligibility screening (§7.1.2)
        year = extract_year(raw_citation, ref.get("year"))
        title = str(ref.get("title") or "").strip()
        journal = str(ref.get("journal") or "").strip()
        authors = ref.get("authors") or []
        if isinstance(authors, str):
            authors = [a.strip() for a in authors.split(";") if a.strip()]

        if not raw_citation_passes_screen(raw_citation, year):
            return "", ""

        # Step 3–6: Multi-source search & scoring (§7.1.3–7.1.6)
        raw_cands = self._query_crossref_biblio(raw_citation) if raw_citation else []
        if title:
            struct_cands = self._query_crossref_structured(title=title, year=year, journal=journal, authors=authors)
            relevant = target_titles is None or any(could_be_same_title(title, t) for t in target_titles)
            oa_cands = self._query_openalex(title=title, year=year) if relevant else []
            return self._score_parsed_candidates(
                title=title,
                year=year,
                journal=journal,
                authors=authors,
                raw_citation=raw_citation,
                candidates=[*raw_cands, *struct_cands, *oa_cands],
            )
        if raw_cands:
            return self._score_unparsed_candidates(raw_citation=raw_citation, candidates=raw_cands)
        return "", ""

    def augment_references(
        self, refs: List[Dict[str, Any]], *, target_titles: Optional[Sequence[str]] = None, max_workers: int = 8
    ) -> List[Dict[str, Any]]:
        """Resolve and augment DOIs in-place (returning a new list) for a document's reference list."""
        out = [dict(r) for r in refs]
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futs = {pool.submit(self.resolve_reference, r, target_titles): idx for idx, r in enumerate(out)}
            for fut in as_completed(futs):
                idx = futs[fut]
                try:
                    doi, src = fut.result()
                except Exception:
                    self._failed()
                    doi, src = "", ""
                out[idx]["doi"] = doi
                out[idx]["doi_source"] = src
        return out

    def close(self) -> None:
        self.cache.close()
