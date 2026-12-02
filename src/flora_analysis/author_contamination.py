"""All-author cross-arm contamination audit (Protocol §14.6).

Checks whether *any* listed baseline author on an assigned preprint — including
middle authors outside the first-four-plus-last cap used during randomisation —
matches a node in an opposite-arm cluster in the end-of-trial author graph.

Matches the exact identity/tokenization rules of ``osf_sync.author_randomization``
and never outputs email addresses or personal contact details.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

ORCID_RE = re.compile(r"(\d{4}-\d{4}-\d{4}-\d{3}[0-9X]|\d{15}[0-9X])", re.IGNORECASE)


def _norm_space(text: str) -> str:
    return " ".join((text or "").strip().split())


def _to_ascii_lower(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    norm = norm.encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[^a-zA-Z0-9\s]", " ", norm)
    return _norm_space(norm.lower())


def _clean(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    txt = _norm_space(str(raw))
    if not txt or txt.upper() == "NA":
        return None
    return txt


def _valid_orcid(orcid: str) -> bool:
    digits = (orcid or "").replace("-", "").upper()
    if not re.match(r"^\d{15}[0-9X]$", digits):
        return False
    total = 0
    for ch in digits[:-1]:
        total = (total + int(ch)) * 2
    check = (12 - (total % 11)) % 11
    expected = "X" if check == 10 else str(check)
    return digits[-1] == expected


def normalize_orcid(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    m = ORCID_RE.search(str(raw))
    if not m:
        return None
    val = m.group(1).upper()
    if len(val) == 16:
        val = "-".join(val[i : i + 4] for i in range(0, 16, 4))
    return val if _valid_orcid(val) else None


def _is_initials_only(given: str) -> bool:
    parts = given.replace(".", " ").split()
    return bool(parts) and all(len(p) <= 1 for p in parts)


def _initials_of(given: str) -> str:
    return "".join(p[0] for p in given.split() if p)


def build_author_tokens(
    *,
    full_name: str = "",
    given: str = "",
    surname: str = "",
    osf_user_id: Optional[str] = None,
    orcid: Optional[str] = None,
) -> List[str]:
    """Generate author identity tokens matching ``osf_sync.author_randomization``."""
    tokens: List[str] = []
    norm_orcid = normalize_orcid(orcid)
    if norm_orcid:
        tokens.append(f"orcid:{norm_orcid}")
    clean_osf = _clean(osf_user_id)
    if clean_osf:
        tokens.append(f"osf:{clean_osf}")

    n_surname = _to_ascii_lower(surname)
    n_given = _to_ascii_lower(given)
    if not n_surname and full_name:
        parts = _to_ascii_lower(full_name).split()
        if parts:
            n_surname = parts[-1]
            n_given = " ".join(parts[:-1])

    if n_surname:
        tokens.append(f"namefull:{n_surname}|{n_given}")
        initials = _initials_of(n_given)
        if initials and _is_initials_only(n_given):
            tokens.append(f"nameinit:{n_surname}|{initials}")
    elif full_name:
        tokens.append(f"nameraw:{_to_ascii_lower(full_name)}")

    seen: Set[str] = set()
    out: List[str] = []
    for tok in tokens:
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def extract_all_baseline_author_tokens(
    *,
    tei_authors: Optional[Sequence[str]],
    raw_preprint: Any,
    email_candidates: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[List[List[str]], int]:
    """Extract token lists for ALL listed baseline authors and return ``(token_lists, team_size)``.

    Email addresses from ``email_candidates`` are deliberately ignored; only
    author names / ORCIDs / OSF user IDs are tokenized for graph matching.
    """
    raw_obj: Dict[str, Any] = {}
    if isinstance(raw_preprint, Mapping):
        raw_obj = dict(raw_preprint)
    elif isinstance(raw_preprint, str):
        try:
            parsed = json.loads(raw_preprint)
            if isinstance(parsed, dict):
                raw_obj = parsed
        except Exception:
            raw_obj = {}

    contrib_ids: List[str] = []
    rel = (raw_obj.get("relationships") or {}).get("contributors") or {}
    data = rel.get("data")
    if isinstance(data, list):
        seen_c: Set[str] = set()
        for row in data:
            cid = _clean((row or {}).get("id"))
            if cid and cid not in seen_c:
                seen_c.add(cid)
                contrib_ids.append(cid)

    names = [_clean(a) for a in (tei_authors or []) if _clean(a)]
    token_groups: List[List[str]] = []

    if names:
        for idx, name in enumerate(names):
            osf_uid = contrib_ids[idx] if idx < len(contrib_ids) else None
            toks = build_author_tokens(full_name=name or "", osf_user_id=osf_uid)
            if toks:
                token_groups.append(toks)
        # Include any extra OSF contributor IDs beyond TEI author count
        for osf_uid in contrib_ids[len(names) :]:
            token_groups.append(build_author_tokens(osf_user_id=osf_uid))
    elif contrib_ids:
        for osf_uid in contrib_ids:
            token_groups.append(build_author_tokens(osf_user_id=osf_uid))

    # Also capture ORCIDs / OSF IDs from structured author_email_candidates if present
    # (never reading or storing email values).
    if isinstance(email_candidates, (list, tuple)):
        for cand in email_candidates:
            if not isinstance(cand, Mapping):
                continue
            cand_orcid = normalize_orcid(
                cand.get("orcid") or cand.get("orcid_id") or cand.get("author_orcid")
            )
            cand_name = _clean(cand.get("name") or cand.get("author_name") or cand.get("full_name"))
            cand_osf = _clean(cand.get("osf_user_id") or cand.get("osf_id"))
            if cand_orcid or cand_name or cand_osf:
                toks = build_author_tokens(
                    full_name=cand_name or "",
                    osf_user_id=cand_osf,
                    orcid=cand_orcid,
                )
                if toks:
                    token_groups.append(toks)

    team_size = max(len(names), len(contrib_ids))
    return token_groups, team_size


@dataclass(frozen=True)
class ContaminationResult:
    cross_arm_all_author_overlap: bool
    opposite_arm_cluster_count: int
    opposite_arm_cluster_ids: List[str]
    team_size: int


class EndOfTrialAuthorGraph:
    """In-memory index of the end-of-trial author graph for §14.6 contamination checks."""

    def __init__(
        self,
        *,
        nodes: Iterable[Mapping[str, Any]],
        tokens: Iterable[Mapping[str, Any]],
        clusters: Iterable[Mapping[str, Any]],
    ) -> None:
        self.cluster_arm: Dict[str, str] = {}
        for c in clusters:
            cid = str(c.get("cluster_id") or "").strip()
            arm = str(c.get("arm") or "").strip().lower()
            if cid and arm in {"treatment", "control"}:
                self.cluster_arm[cid] = arm

        self.node_cluster: Dict[str, str] = {}
        self.node_orcids: Dict[str, Set[str]] = {}
        for n in nodes:
            nid = str(n.get("node_id") or "").strip()
            cid = str(n.get("cluster_id") or "").strip()
            if nid:
                self.node_cluster[nid] = cid
                orcids = {
                    o
                    for o in (normalize_orcid(x) for x in (n.get("orcids") or []))
                    if o
                }
                self.node_orcids[nid] = orcids

        self.token_to_nodes: Dict[str, Set[str]] = defaultdict(set)
        self.namefull_by_surname: Dict[str, List[Tuple[str, str, str]]] = defaultdict(list)
        self.nameinit_by_surname: Dict[str, List[Tuple[str, str, str]]] = defaultdict(list)

        for row in tokens:
            tok = str(row.get("token") or "").strip()
            nid = str(row.get("node_id") or "").strip()
            if not tok or not nid:
                continue
            self.token_to_nodes[tok].add(nid)
            if tok.startswith("namefull:"):
                rest = tok[len("namefull:") :]
                if "|" in rest:
                    surname, given = rest.split("|", 1)
                    self.namefull_by_surname[surname].append((tok, given, nid))
            elif tok.startswith("nameinit:"):
                rest = tok[len("nameinit:") :]
                if "|" in rest:
                    surname, initials = rest.split("|", 1)
                    self.nameinit_by_surname[surname].append((tok, initials, nid))

    def _matching_nodes_for_author(self, author_tokens: Sequence[str]) -> Set[str]:
        author_orcids = {
            tok[len("orcid:") :] for tok in author_tokens if tok.startswith("orcid:")
        }
        matched: Set[str] = set()

        for tok in author_tokens:
            if tok in self.token_to_nodes:
                matched.update(self.token_to_nodes[tok])

            # Initials-only author record matching compatible full-name graph nodes (§8.2)
            if tok.startswith("nameinit:"):
                surname, initials = tok[len("nameinit:") :].split("|", 1)
                for _ftok, given, nid in self.namefull_by_surname.get(surname, []):
                    if _initials_of(given) == initials:
                        matched.add(nid)

            # Full-name author record matching compatible initials-only graph nodes (§8.2)
            if tok.startswith("namefull:"):
                surname, given = tok[len("namefull:") :].split("|", 1)
                initials = _initials_of(given)
                if initials:
                    for _itok, node_init, nid in self.nameinit_by_surname.get(surname, []):
                        if node_init == initials:
                            matched.add(nid)

        # Protocol §8.2: distinct ORCIDs are treated as distinct identities
        if author_orcids:
            filtered: Set[str] = set()
            for nid in matched:
                node_orcids = self.node_orcids.get(nid, set())
                if node_orcids and not (author_orcids & node_orcids):
                    continue
                filtered.add(nid)
            return filtered
        return matched

    def check_preprint(
        self,
        *,
        assigned_arm: str,
        tei_authors: Optional[Sequence[str]],
        raw_preprint: Any,
        email_candidates: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> ContaminationResult:
        arm = str(assigned_arm or "").strip().lower()
        opposite = "control" if arm == "treatment" else "treatment" if arm == "control" else ""
        token_groups, team_size = extract_all_baseline_author_tokens(
            tei_authors=tei_authors,
            raw_preprint=raw_preprint,
            email_candidates=email_candidates,
        )
        opp_clusters: Set[str] = set()
        if opposite:
            for toks in token_groups:
                for nid in self._matching_nodes_for_author(toks):
                    cid = self.node_cluster.get(nid, "")
                    if cid and self.cluster_arm.get(cid) == opposite:
                        opp_clusters.add(cid)

        sorted_opp = sorted(opp_clusters)
        return ContaminationResult(
            cross_arm_all_author_overlap=bool(sorted_opp),
            opposite_arm_cluster_count=len(sorted_opp),
            opposite_arm_cluster_ids=sorted_opp,
            team_size=team_size,
        )
