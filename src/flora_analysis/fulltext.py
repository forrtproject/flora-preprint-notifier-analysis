"""Download follow-up PDFs, check that a "published" PDF is the published version, and run GROBID."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from rapidfuzz import fuzz

from .vor_matching import norm_title

REPO_ROOT = Path(__file__).resolve().parents[2]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_pdf(path: Path) -> bool:
    return path.exists() and b"%PDF" in path.open("rb").read(1024)


def download(session: requests.Session, url: str, dest: Path, *, attempts: int = 4) -> Tuple[bool, str]:
    """Fetch ``url`` into ``dest``; retry rate limits, server errors and dropped connections."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    err = ""
    for attempt in range(1, attempts + 1):
        try:
            with session.get(url, stream=True, timeout=90) as resp:
                if resp.status_code == 200:
                    with tmp.open("wb") as fh:
                        for chunk in resp.iter_content(chunk_size=65536):
                            fh.write(chunk)
                    tmp.replace(dest)
                    return True, ""
                err = f"HTTP {resp.status_code}"
                # OSF's file service answers 403 during outages
                if resp.status_code not in (403, 429, 500, 502, 503, 504):
                    break
        except requests.RequestException as exc:
            err = type(exc).__name__
        if attempt < attempts:
            time.sleep(min(30, 3 ** attempt))
    tmp.unlink(missing_ok=True)
    return False, err


def pdf_text(path: Path, first: int, last: int) -> str:
    p = subprocess.run(["pdftotext", "-f", str(first), "-l", str(last), str(path), "-"],
                       capture_output=True, text=True, errors="replace")
    return p.stdout or ""


# ---------- is this the published version? ----------

_ACCEPTED = re.compile(
    r"accepted (?:author )?manuscript|author['’]?s? accepted|accepted version|not the (?:version|copy) of record"
    r"|not the final published|post-?print|accepted for publication|uncorrected proof|journal pre-?proof", re.I)
_PREPRINT = re.compile(
    r"psyarxiv|socarxiv|edarxiv|metaarxiv|osf\.io/preprints|10\.3123[45]/osf|10\.31219/osf|10\.35542/osf"
    r"|\bthis (?:is a )?preprint|\bpre-?print\b|not (?:yet )?(?:been )?peer[- ]reviewed|submitted for publication"
    r"|manuscript (?:submitted|under review)|currently under review|arxiv:\d", re.I)
_PUBLISHED = re.compile(
    r"©|copyright|creative commons|published (?:online|by)|\breceived\b.{0,120}\baccepted\b|article history|\bissn\b", re.I | re.S)


def classify_vor_text(front: str, *, vor_doi: str, journal: str = "") -> str:
    """Return published | accepted_manuscript | preprint | unknown from the first pages of a PDF.

    Only ``published`` is used automatically. A preprint passed off as the published version
    would read as "reference list unchanged", so anything short of clear evidence goes to review.
    """
    # Taylor & Francis licence line on typeset articles, not a description of this file
    front = re.sub(r"posting\s+of\s+the\s+Accepted\s+Manuscript", "", front, flags=re.I)
    squeezed = re.sub(r"\s+", "", front).lower()
    has_doi = bool(vor_doi) and re.sub(r"\s+", "", vor_doi).lower() in squeezed
    norm = lambda s: " ".join(re.sub(r"[^\w]+", " ", s.lower().replace("&amp;", "&").replace("&", "and")).split())
    # Running heads are often letter-spaced, so spaces are ignored; one-word titles ("Emotion") are ordinary words
    has_journal = len(norm(journal).split()) >= 2 and norm(journal).replace(" ", "") in norm(front).replace(" ", "")
    has_published_mark = bool(_PUBLISHED.search(front))
    if _ACCEPTED.search(front):
        # "accepted for publication" also appears in history lines of typeset articles
        return "published" if has_doi and has_journal and has_published_mark and not _PREPRINT.search(front) \
            and not re.search(r"manuscript|copy of record|pre-?proof|post-?print", _ACCEPTED.search(front)[0], re.I) \
            else "accepted_manuscript"
    if _PREPRINT.search(front):
        return "unknown" if has_doi else "preprint"  # a preprint may cite its published version, and vice versa
    if has_doi and (has_published_mark or has_journal):
        return "published"
    if has_journal and has_published_mark:
        return "published"
    return "unknown"


def classify_vor_pdf(path: Path, *, vor_doi: str, title: str, journal: str = "") -> str:
    front = pdf_text(path, 1, 2)
    if fuzz.partial_ratio(norm_title(title), norm_title(front)) < 85:
        return "title_not_found"  # possibly another paper from the same journal
    check = classify_vor_text(front, vor_doi=vor_doi, journal=journal)
    # Conference abstracts share title and authors with the preprint but are not its published version
    return "short_document" if check == "published" and not pdf_text(path, 4, 4).strip() else check


# ---------- published versions ----------

def unpaywall_published_urls(session: requests.Session, doi: str, mailto: str) -> List[str]:
    try:
        r = session.get(f"https://api.unpaywall.org/v2/{doi}", params={"email": mailto}, timeout=30)
        locs = r.json().get("oa_locations") or [] if r.status_code == 200 else []
    except (requests.RequestException, ValueError):
        return []
    return [l["url_for_pdf"] for l in locs if l.get("url_for_pdf") and l.get("version") == "publishedVersion"]


def download_paper_cmd() -> Optional[Path]:
    """The download-paper skill; set DOWNLOAD_PAPER_DIR if it lives elsewhere."""
    p = Path(os.getenv("DOWNLOAD_PAPER_DIR") or Path.home() / ".claude/skills/download-paper") / "download_paper.py"
    return p if p.exists() else None


def fetch_vor_candidates(session: requests.Session, *, doi: str, title: str, mailto: str, scratch: Path, browser: bool):
    """Yield (route, path) for each copy found, best first. The caller checks which one is usable."""
    scratch.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w.-]+", "_", doi)
    if mailto:
        for i, url in enumerate(unpaywall_published_urls(session, doi, mailto)[:3]):
            dest = scratch / f"{stem}__unpaywall{i}.pdf"
            if download(session, url, dest, attempts=2)[0] and is_pdf(dest):
                yield "unpaywall_published", dest
    if cmd := download_paper_cmd():
        args = [str(cmd), "--doi", doi, "--title", title]
        if browser:
            args += ["--wait", "120"]  # seconds for a person at a sign-in or bot check
        else:
            args.append("--no-browser")
        try:
            # The skill may only drive Chrome through OpenCode browse, never its AppleScript fallback
            p = subprocess.run(args, capture_output=True, text=True, timeout=900,
                               env={**os.environ, "DOWNLOAD_PAPER_BACKEND": "browse"})
            out = Path(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 and p.stdout.strip() else None
            (scratch / f"{stem}__download_paper.log").write_text(p.stderr)
        except (subprocess.TimeoutExpired, OSError):
            out = None
        if out and is_pdf(out):
            yield "download_paper", out


def convert_to_pdf(src: Path, dest: Path) -> bool:
    try:
        subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(dest.parent), str(src)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
    except (subprocess.SubprocessError, OSError):
        return False
    made = dest.parent / f"{src.stem}.pdf"
    if made != dest and made.exists():
        made.replace(dest)
    return is_pdf(dest)


# ---------- GROBID ----------

def my_grobid_cmd() -> Optional[Path]:
    """The my_grobid client (GROBID on GitHub Actions); set MY_GROBID if it lives elsewhere."""
    for p in (os.getenv("MY_GROBID"), REPO_ROOT.parent.parent / "my_grobid" / "my_grobid.py", shutil.which("my_grobid.py")):
        if p and Path(p).exists():
            return Path(p)
    return None


def load_grobid_results(tei_dir: Path) -> Dict[str, Dict[str, Any]]:
    path = tei_dir / "results.json"
    return {r["id"]: r for r in json.loads(path.read_text())} if path.exists() else {}


def run_my_grobid(pdf_dir: Path, tei_dir: Path, *, batch: int = 200) -> None:
    cmd = my_grobid_cmd()
    if cmd is None:
        raise SystemExit("my_grobid.py not found; set MY_GROBID or use --grobid-backend local")
    rc = subprocess.run([str(cmd), "run", str(pdf_dir), str(tei_dir), "--batch", str(batch)]).returncode
    results = load_grobid_results(tei_dir)
    # Exit 1 covers unreadable PDFs as well as broken runs; only the latter leave PDFs unaccounted for
    missing = [p.stem for p in pdf_dir.glob("*.pdf")
               if not (tei_dir / f"{p.stem}.tei.xml").exists()
               and results.get(p.stem, {}).get("status") not in {"ok", "parse_failed"}]
    if rc == 2 or missing:
        raise SystemExit(f"GROBID run incomplete ({len(missing)} PDFs without a result); rerun --stage grobid")


def run_local_grobid(pdf_dir: Path, tei_dir: Path, grobid_url: str) -> None:
    tei_dir.mkdir(parents=True, exist_ok=True)
    results = load_grobid_results(tei_dir)
    for pdf in sorted(pdf_dir.glob("*.pdf")):
        out = tei_dir / f"{pdf.stem}.tei.xml"
        if out.exists():
            continue
        row: Dict[str, Any] = {"id": pdf.stem, "pdf_sha256": sha256(pdf), "grobid_image": f"local:{grobid_url}"}
        try:
            with pdf.open("rb") as fh:
                r = requests.post(grobid_url.rstrip("/") + "/api/processFulltextDocument",
                                  files={"input": ("file.pdf", fh, "application/pdf")},
                                  data={"consolidateHeader": "1", "includeRawCitations": "1"}, timeout=300)
            ok = r.status_code == 200 and "<TEI" in r.text
            row.update(status="ok" if ok else "parse_failed", http_code=r.status_code, error="" if ok else r.text[:300])
            if ok:
                out.write_bytes(r.content)
        except requests.RequestException as exc:
            row.update(status="grobid_unreachable", error=type(exc).__name__)
        results[pdf.stem] = row
        (tei_dir / "results.json").write_text(json.dumps([results[k] for k in sorted(results)], indent=1) + "\n")
