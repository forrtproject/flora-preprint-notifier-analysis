"""Reference extraction and DOI augmentation with the notifier's own code (Protocol §7.1, §11.2 "same pipeline").

Imports ``osf_sync`` from a checkout of flora_preprint_notifier and runs it without any database:
AWS credentials are replaced by dummies, the repository class by a stub and the API cache by a
local SQLite file. Only the network layer differs from production: lookups that fail because of an
outage or rate limit are retried, counted and never cached, whereas production treats them as
"no result". OpenAlex title searches are metered, so they can be limited to references whose title
resembles a target study; a candidate needs a title match of at least 90 to be accepted.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import logging
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import requests
from rapidfuzz import fuzz

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_NOTIFIER = REPO_ROOT.parent / "flora_preprint_notifier"
TRANSIENT = (408, 429, 500, 502, 503, 504)


class LocalSqliteCache:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("CREATE TABLE IF NOT EXISTS api_cache (k TEXT PRIMARY KEY, v TEXT NOT NULL, ts REAL NOT NULL)")
        self._conn.commit()

    def get(self, key: str) -> Tuple[bool, Any]:
        with self._lock:
            row = self._conn.execute("SELECT v FROM api_cache WHERE k = ?", (key,)).fetchone()
        return (True, json.loads(row[0])) if row else (False, None)

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO api_cache VALUES (?, ?, ?)", (key, json.dumps(value), time.time()))
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def could_be_same_title(a: str, b: str) -> bool:
    """Generous on purpose: punctuation varies between registries, and acceptance needs 90 later on."""
    spaced = [" ".join(re.sub(r"[^\w]+", " ", x.lower()).split()) for x in (a, b)]
    joined = [re.sub(r"[^\w\s]+", "", x.lower()) for x in (a, b)]
    return max(fuzz.token_set_ratio(*spaced), fuzz.token_set_ratio(*joined)) >= 65


class _Requests:
    """Stands in for the ``requests`` module inside the production code."""

    def __init__(self, owner: "ProductionReferences") -> None:
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        return getattr(requests, name)

    def get(self, url: str, **kw: Any) -> requests.Response:
        return self._owner.http_get(url, **kw)

    def Session(self) -> Any:  # noqa: N802
        return SimpleNamespace(get=self.get, headers={})


class ProductionReferences:
    def __init__(self, *, cache_path: Path, mailto: str = "", notifier_repo: Optional[Path] = None) -> None:
        self.repo = Path(notifier_repo or os.getenv("NOTIFIER_REPO") or DEFAULT_NOTIFIER)
        if not (self.repo / "osf_sync" / "augmentation").is_dir():
            raise SystemExit(f"flora_preprint_notifier not found at {self.repo}; set NOTIFIER_REPO")
        self.cache = LocalSqliteCache(cache_path)
        self.mailto = mailto
        self.failed_lookups = 0
        self._count = threading.Lock()
        self._here = threading.local()  # failures and target titles of the reference being processed
        self._crossref, self._next_slot = threading.Semaphore(3), 0.0  # Crossref's limits: 3 at a time, 3 per second
        self._openalex_key = os.getenv("OPENALEX_API_KEY", "")
        self._load()

    # ---------- production code without its database ----------

    def _load(self) -> None:
        os.environ.update(AWS_ACCESS_KEY_ID="disabled", AWS_SECRET_ACCESS_KEY="disabled", AWS_SESSION_TOKEN="disabled",
                          DYNAMO_LOCAL_URL="http://127.0.0.1:9", AWS_EC2_METADATA_DISABLED="true")
        if str(self.repo) not in sys.path:
            sys.path.insert(0, str(self.repo))
        mod = lambda name: importlib.import_module(f"osf_sync.{name}")
        self.lookup = lookup = mod("augmentation.doi_multi_method_lookup")
        self.method, self.to_db = mod("augmentation.doi_multi_method"), mod("augmentation.extract_to_db")
        self.tei, self.prepo = mod("augmentation.extract_preprints_and_references"), mod("dynamo.preprints_repo")
        self.crossref, openalex = mod("augmentation.matching_crossref"), mod("augmentation.doi_check_openalex")
        for name in list(logging.root.manager.loggerDict):
            if name.startswith("osf_sync"):
                logging.getLogger(name).setLevel(logging.CRITICAL)

        shim = _Requests(self)
        for m in (lookup, self.crossref, openalex, self.prepo):
            m.requests = shim
        lookup._api_cache = None
        lookup._cache_get, lookup._cache_set, lookup._cached = self._cache_get, self._cache_set, self._cached

        raw_request, raw_openalex = self.crossref._crossref_request, lookup._fetch_openalex_candidates

        def crossref_request(*a: Any, **k: Any) -> Any:
            result = raw_request(*a, **k)
            if result is None and getattr(self._here, "last", 0) not in range(400, 500):
                self._fail()
            return result

        def openalex_candidates(title: str, year: Optional[int], mailto: str, debug: bool) -> List[Dict[str, Any]]:
            wanted = getattr(self._here, "titles", None)
            if wanted is not None and not any(could_be_same_title(title, t) for t in wanted):
                return []
            return raw_openalex(title, year, mailto, debug)

        self.crossref._crossref_request = crossref_request
        lookup._fetch_openalex_candidates = openalex_candidates

    def version(self) -> str:
        git = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], capture_output=True, text=True).stdout.strip()
        return git("log", "-1", "--format=%h", "--", "osf_sync/augmentation", "osf_sync/dynamo/preprints_repo.py") + (
            "-modified" if git("status", "--porcelain", "--", "osf_sync") else "")

    # ---------- network and cache ----------

    def _fail(self) -> None:
        self._here.fails = getattr(self._here, "fails", 0) + 1
        with self._count:
            self.failed_lookups += 1

    def _pace_crossref(self) -> None:
        with self._count:
            now = time.monotonic()
            slot = self._next_slot = max(now, self._next_slot + 0.4)
        time.sleep(slot - now)

    def http_get(self, url: str, **kw: Any) -> requests.Response:
        search = "api.crossref.org/works" in url and "/transform" not in url  # production retries these itself
        if "api.openalex.org" in url and self._openalex_key:
            kw["params"] = {**(kw.get("params") or {}), "api_key": self._openalex_key}
        kw.setdefault("timeout", 30)
        attempts, resp, error = 1 if search else 5, None, None
        for attempt in range(1, attempts + 1):
            wait, resp, error = min(30.0, 1.5 * 2 ** (attempt - 1)), None, None
            try:
                with self._crossref if "crossref.org" in url else contextlib.nullcontext():
                    if "crossref.org" in url:
                        self._pace_crossref()
                    resp = requests.get(url, **kw)
            except requests.RequestException as exc:
                error = exc
            status = resp.status_code if resp is not None else 0
            # 429 must not look like a lasting client error to crossref_request
            self._here.last = 0 if status in (401, 403, *TRANSIENT) else status
            if status and status not in TRANSIENT:
                break
            if resp is not None and resp.headers.get("Retry-After", "").isdigit():
                wait = min(60.0, float(resp.headers["Retry-After"]))
            if attempt < attempts:
                time.sleep(wait * (0.75 + 0.5 * random.random()))
        if not search and (resp is None or resp.status_code in (401, 403, *TRANSIENT)):
            self._fail()
        if resp is None:
            raise error  # type: ignore[misc]
        return resp

    def _cache_get(self, key: str) -> Tuple[bool, Any]:
        return self.cache.get(hashlib.sha256(key.encode()).hexdigest())

    def _cache_set(self, key: str, value: Any) -> None:
        self.cache.put(hashlib.sha256(key.encode()).hexdigest(), self.lookup._slim_crossref_items(value))

    def _cached(self, key: str, fn: Any, *args: Any, **kw: Any) -> Any:
        found, hit = self._cache_get(key)
        if found:
            return hit
        before = getattr(self._here, "fails", 0)
        value = fn(*args, **kw)
        if getattr(self._here, "fails", 0) == before:
            self._cache_set(key, value)
        return value

    # ---------- the two production steps ----------

    def parse_tei(self, path: Path) -> List[Dict[str, Any]]:
        return self.tei.TEIExtractor().parse_file(str(path))["references"]

    def validate_dois(self, refs: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """``write_extraction`` with a stub in place of the database; returns the rows it would write."""
        rows: List[Dict[str, Any]] = []
        prepare = self.prepo.PreprintsRepo.prepare_reference_item

        class Batch:
            def put_item(self, Item: Dict[str, Any]) -> None:  # noqa: N803
                rows.append(Item)

        stub = SimpleNamespace(
            t_preprints=SimpleNamespace(get_item=lambda **k: {}), upsert_tei=lambda *a, **k: None,
            prepare_reference_item=lambda osf_id, ref: prepare(None, osf_id, ref),
            t_refs=SimpleNamespace(batch_writer=lambda: contextlib.nullcontext(Batch())), mark_extracted=lambda *a: None)
        real = self.to_db.PreprintsRepo
        self.to_db.PreprintsRepo = lambda: stub
        try:
            self.to_db.write_extraction("local", {}, list(refs), raise_on_error=True)
        finally:
            self.to_db.PreprintsRepo = real
        # The placeholder ID must never reach the output, where it would detach references from their paper
        return [{k: v for k, v in r.items() if k not in {"osf_id", "updated_at"}} for r in rows]

    def augment(self, rows: Sequence[Dict[str, Any]], *, target_titles: Optional[Sequence[str]] = None,
                workers: int = 6) -> List[Dict[str, Any]]:
        """``enrich_missing_with_multi_method`` for rows without a DOI."""
        def one(row: Dict[str, Any]) -> Dict[str, Any]:
            row = dict(row)
            if str(row.get("doi") or "").strip():
                return row
            self._here.titles = target_titles
            try:
                res = self.lookup.process_reference(
                    row, threshold=int(self.lookup.STRUCTURED_THRESHOLD_DEFAULT), mailto=self.mailto, screen_raw=True)
                doi = self.method._resolve_final_doi(res)
                if doi and res.get("status") == "matched":
                    source = self.method._resolve_source(res.get("final_method"))
                    if norm := self.prepo._normalize_reference_doi(doi, source=source):
                        row.update(doi=norm, doi_source=source)
            except Exception:
                self._fail()
            return row

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(one, rows))

    def title_of(self, doi: str) -> str:
        """Registered title of any DOI ("" if none), across registration agencies."""
        def fetch() -> str:
            try:
                resp = self.http_get(f"https://doi.org/{doi}", headers={"Accept": "application/vnd.citationstyles.csl+json"})
                title = resp.json().get("title") if resp.status_code == 200 else ""
            except (requests.RequestException, ValueError):
                return ""
            return str((title[0] if title else "") if isinstance(title, list) else title or "")

        return self._cached(f"csl_title:{doi}", fetch)

    def close(self) -> None:
        self.cache.close()
