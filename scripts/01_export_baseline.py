#!/usr/bin/env python3
"""Read-only export of locked, PII-free baseline trial tables from production DynamoDB.

Writes to ``data/baseline/``:
  - ``cohort.csv``               One row per assigned record (with deduplication & exclusion flags)
  - ``baseline_pairs.csv``       One row per frozen (osf_id, original_doi, replication_doi) target pair
  - ``baseline_references.csv``  One row per baseline reference for all assigned preprints
  - ``screening_ledger.csv``     PII-free version- & preprint-level screening ledger for CONSORT counts
  - ``baseline_metadata.json``   Export timestamp, table counts, sync_state, backup inventory
  - ``baseline_audit_report.md`` Human-readable reconciliation & exception audit

Strictly read-only: never writes to DynamoDB/S3, never sends email, never prints or writes
author email addresses or AWS credentials.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from flora_analysis.author_contamination import EndOfTrialAuthorGraph  # noqa: E402
from flora_analysis.baseline_logic import (  # noqa: E402
    determine_baseline_exclusion,
    resolve_baseline_targets,
    select_primary_assigned_ids,
)
from flora_analysis.common import (  # noqa: E402
    collapse_sparse_servers,
    json_safe,
    load_analysis_config,
    normalize_doi,
    parse_osf_id,
)
from flora_analysis.flora_history import (  # noqa: E402
    build_pair_outcome_lookup,
    load_flora_csv,
    load_flora_filter_log,
)

DEFAULT_NOTIFIER_ENV = REPO_ROOT.parent / "flora_preprint_notifier" / ".env"
DEFAULT_FLORA_CSV = REPO_ROOT.parent / "flora_preprint_notifier" / "data" / "flora.csv"
DEFAULT_FRED_UNFILTERED = REPO_ROOT.parent / "fred_data" / "output" / "flora.csv"
DEFAULT_FRED_FILTER_LOG = REPO_ROOT.parent / "fred_data" / "output" / "flora_filter_log.csv"


def _scan_all(table, projection: Optional[str] = None, expr_names: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    kwargs: Dict[str, Any] = {}
    if projection:
        kwargs["ProjectionExpression"] = projection
    if expr_names:
        kwargs["ExpressionAttributeNames"] = expr_names
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _batch_get_items(
    client,
    table_name: str,
    key_name: str,
    keys: Sequence[str],
    projection: Optional[str] = None,
    expr_names: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    deser = TypeDeserializer()
    out: Dict[str, Dict[str, Any]] = {}
    unique_keys = sorted(set(keys))
    for start in range(0, len(unique_keys), 100):
        chunk = unique_keys[start : start + 100]
        req: Dict[str, Any] = {"Keys": [{key_name: {"S": k}} for k in chunk]}
        if projection:
            req["ProjectionExpression"] = projection
        if expr_names:
            req["ExpressionAttributeNames"] = expr_names
        pending: Dict[str, Any] = {table_name: req}
        while pending:
            resp = client.batch_get_item(RequestItems=pending)
            for raw_item in resp.get("Responses", {}).get(table_name, []):
                py = {k: deser.deserialize(v) for k, v in raw_item.items()}
                out[str(py[key_name])] = py
            pending = resp.get("UnprocessedKeys") or {}
    return out


def _query_refs_for_one(table, osf_id: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    kwargs: Dict[str, Any] = {
        "KeyConditionExpression": "osf_id = :oid",
        "ExpressionAttributeValues": {":oid": osf_id},
    }
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _recipient_count(value: Any) -> int:
    if isinstance(value, (list, tuple, set)):
        parts = value
    elif value:
        parts = str(value).split(",")
    else:
        parts = []
    return sum(1 for p in parts if str(p).strip())


def _list_s3_tei_keys(region: str, bucket: str) -> Dict[str, str]:
    """Return mapping ``{osf_id: s3_key}`` for TEI XML files retained in S3.

    Handles both ``tei/<provider>/<osf_id>/tei.xml`` and flat ``<osf_id>.tei.xml`` layouts.
    """
    s3 = boto3.client("s3", region_name=region, config=Config(retries={"max_attempts": 10, "mode": "standard"}))
    paginator = s3.get_paginator("list_objects_v2")
    found: Dict[str, str] = {}
    for page in paginator.paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            p = Path(key)
            name = p.name
            if name in {"tei.xml", "tei.xml.gz"} and len(p.parts) >= 2:
                osf_id = p.parent.name
            else:
                osf_id = name
                for suffix in (".tei.xml.gz", ".tei.xml", ".xml.gz", ".xml"):
                    if osf_id.endswith(suffix):
                        osf_id = osf_id[: -len(suffix)]
                        break
            if osf_id:
                found[osf_id] = key
    return found


def _write_csv(path: Path, fieldnames: Sequence[str], rows: Iterable[Mapping[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in fieldnames})
            count += 1
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description="Export PII-free baseline trial snapshot from DynamoDB (read-only).")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_NOTIFIER_ENV, help="Path to notifier .env with AWS/table vars")
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "config" / "analysis_config.json")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "data" / "baseline")
    parser.add_argument("--flora-csv", type=Path, default=DEFAULT_FLORA_CSV, help="Sep 17 filtered FLoRA CSV for label enrichment")
    parser.add_argument("--flora-unfiltered-csv", type=Path, default=DEFAULT_FRED_UNFILTERED)
    parser.add_argument("--flora-filter-log", type=Path, default=DEFAULT_FRED_FILTER_LOG)
    parser.add_argument("--workers", type=int, default=16, help="Thread workers for per-preprint reference queries")
    parser.add_argument("--skip-s3", action="store_true", help="Skip S3 TEI cache inventory")
    parser.add_argument("--skip-screening-ledger", action="store_true", help="Skip full projected scan of prod_preprints")
    args = parser.parse_args()

    if args.env_file.exists():
        load_dotenv(args.env_file, override=False)

    cfg = load_analysis_config(args.config)
    region = os.getenv("AWS_REGION", "eu-north-1")
    boto_cfg = Config(retries={"max_attempts": 10, "mode": "standard"}, max_pool_connections=max(20, args.workers + 4))
    ddb = boto3.resource("dynamodb", region_name=region, config=boto_cfg)
    client = boto3.client("dynamodb", region_name=region, config=boto_cfg)

    t_preprints_name = os.environ.get("DDB_TABLE_PREPRINTS", "prod_preprints")
    t_refs_name = os.environ.get("DDB_TABLE_REFERENCES", "prod_preprint_references")
    t_tei_name = os.environ.get("DDB_TABLE_TEI", "prod_preprint_tei")
    t_excl_name = os.environ.get("DDB_TABLE_EXCLUDED_PREPRINTS", "prod_excluded_preprints")
    t_assign_name = os.environ.get("DDB_TABLE_TRIAL_ASSIGNMENTS", "prod_trial_preprint_assignments")
    t_clusters_name = os.environ.get("DDB_TABLE_TRIAL_CLUSTERS", "prod_trial_clusters")
    t_nodes_name = os.environ.get("DDB_TABLE_TRIAL_AUTHOR_NODES", "prod_trial_author_nodes")
    t_tokens_name = os.environ.get("DDB_TABLE_TRIAL_AUTHOR_TOKENS", "prod_trial_author_tokens")
    t_supp_name = os.environ.get("DDB_TABLE_EMAIL_SUPPRESSION", "prod_email_suppression")
    t_sync_name = os.environ.get("DDB_TABLE_SYNCSTATE", "prod_sync_state")

    exported_at = dt.datetime.now(dt.timezone.utc).isoformat()
    print(f"[01_export_baseline] Starting read-only export at {exported_at} (region={region})")

    # 1. Load FLoRA CSV snapshots for label enrichment & drift diagnostics
    flora_by_orig = load_flora_csv(args.flora_csv)
    flora_unfiltered = load_flora_csv(args.flora_unfiltered_csv)
    flora_filter_log = load_flora_filter_log(args.flora_filter_log)
    combined_lookup = build_pair_outcome_lookup(flora_unfiltered)
    combined_lookup.update(build_pair_outcome_lookup(flora_by_orig))
    print(
        f"  Loaded FLoRA CSVs: filtered_origs={len(flora_by_orig)}, "
        f"unfiltered_origs={len(flora_unfiltered)}, filter_log_origs={len(flora_filter_log)}"
    )

    # 2. Scan small trial & control tables
    assign_rows = _scan_all(ddb.Table(t_assign_name))
    cluster_rows = _scan_all(ddb.Table(t_clusters_name))
    node_rows = _scan_all(ddb.Table(t_nodes_name))
    token_rows = _scan_all(ddb.Table(t_tokens_name))
    excl_all_rows = _scan_all(
        ddb.Table(t_excl_name),
        projection="osf_id, exclusion_reason, exclusion_stage, excluded_at",
    )
    supp_rows = _scan_all(ddb.Table(t_supp_name), projection="reason, created_at, updated_at")
    sync_rows = _scan_all(ddb.Table(t_sync_name))

    assigned_rows = [r for r in assign_rows if r.get("status") == "assigned"]
    rand_excluded_rows = [r for r in assign_rows if r.get("status") != "assigned"]
    assigned_ids = sorted({str(r["preprint_id"]) for r in assigned_rows})
    print(
        f"  Assignments: assigned={len(assigned_rows)}, rand_excluded={len(rand_excluded_rows)}, "
        f"clusters={len(cluster_rows)}, author_nodes={len(node_rows)}, author_tokens={len(token_rows)}"
    )

    # 3. Build end-of-trial author graph for §14.6 all-author cross-arm contamination check
    author_graph = EndOfTrialAuthorGraph(
        nodes=node_rows,
        tokens=token_rows,
        clusters=cluster_rows,
    )

    # 4. Batch-fetch assigned preprints (excluding email_recipient from output; we only count recipients in memory)
    preprint_proj = (
        "osf_id, provider_id, title, version, doi, links, date_created, date_published, date_modified, "
        "is_published, is_latest_version, reviews_state, "
        "excluded, excluded_reason, excluded_stage, excluded_at, "
        "flora_eligible, flora_eligible_count, flora_screened_at, flora_last_checked, "
        "flora_citation_validation_pending, manual_review_hold, manual_review_reason, "
        "trial_assignment_status, trial_arm, trial_cluster_id, trial_assigned_at, trial_matched_cluster_ids, "
        "queue_email, email_sent, email_sent_at, email_originals, email_recipient, "
        "email_archive_audit_status, email_snapshot_source, email_error, "
        "author_email_candidates, #raw_attr"
    )
    preprints_map = _batch_get_items(
        client,
        t_preprints_name,
        "osf_id",
        assigned_ids,
        projection=preprint_proj,
        expr_names={"#raw_attr": "raw"},
    )
    tei_map = _batch_get_items(
        client,
        t_tei_name,
        "osf_id",
        assigned_ids,
        projection="osf_id, authors, title, published_date, extracted_at",
    )
    excl_by_id = {str(r["osf_id"]): r for r in excl_all_rows}

    # 5. Query all baseline references for assigned preprints (targeted partition queries, never full scan!)
    t_refs = ddb.Table(t_refs_name)
    refs_by_id: Dict[str, List[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(_query_refs_for_one, t_refs, oid): oid for oid in assigned_ids}
        for fut in as_completed(futs):
            oid = futs[fut]
            refs_by_id[oid] = fut.result()
    print(f"  Fetched baseline references for {len(refs_by_id)} assigned preprints ({sum(len(v) for v in refs_by_id.values()):,} rows)")

    # 6. Optional S3 TEI cache inventory
    s3_bucket = os.getenv("TEI_S3_BUCKET", "")
    s3_tei_keys: Dict[str, str] = {}
    if s3_bucket and not args.skip_s3:
        try:
            s3_tei_keys = _list_s3_tei_keys(region, s3_bucket)
            print(f"  S3 TEI cache ({s3_bucket}): {len(s3_tei_keys):,} TEI objects indexed")
        except Exception as exc:
            print(f"  S3 TEI cache check failed ({type(exc).__name__}: {exc}); continuing")

    # 7. Deduplicate base OSF IDs and collapse sparse servers (< min_n)
    dup_dropped_to_kept = select_primary_assigned_ids(assigned_rows, preprints_map)
    min_server_n = int(cfg["statistical_analysis"]["sparse_server_min_n"])
    other_label = str(cfg["statistical_analysis"]["sparse_server_label"])
    non_dup_providers = [
        str(r.get("stratum") or preprints_map.get(str(r["preprint_id"]), {}).get("provider_id") or "unknown").lower()
        for r in assigned_rows
        if str(r["preprint_id"]) not in dup_dropped_to_kept
    ]
    server_map = collapse_sparse_servers(non_dup_providers, min_n=min_server_n, other_label=other_label)

    # 8. Resolve every assigned preprint into cohort, baseline_pairs, and baseline_references
    cohort_rows: List[Dict[str, Any]] = []
    pair_rows: List[Dict[str, Any]] = []
    ref_rows: List[Dict[str, Any]] = []
    audit_exceptions: List[Dict[str, Any]] = []

    for a in sorted(assigned_rows, key=lambda x: str(x["preprint_id"])):
        oid = str(a["preprint_id"])
        base_id, ver = parse_osf_id(oid)
        arm = str(a.get("arm") or "").lower()
        p = preprints_map.get(oid, {})
        tei = tei_map.get(oid, {})
        refs = refs_by_id.get(oid, [])
        links = p.get("links") if isinstance(p.get("links"), Mapping) else {}

        provider_id = str(a.get("stratum") or p.get("provider_id") or "unknown").lower()
        server_collapsed = server_map.get(provider_id, other_label)

        res = resolve_baseline_targets(
            osf_id=oid,
            arm=arm,
            preprint=p,
            refs=refs,
            flora_lookup=combined_lookup,
            flora_by_orig=flora_by_orig,
            flora_unfiltered_by_orig=flora_unfiltered,
            flora_filter_log=flora_filter_log,
        )
        dup_kept = dup_dropped_to_kept.get(oid)
        is_excl, excl_reason = determine_baseline_exclusion(
            osf_id=oid,
            preprint=p,
            resolution=res,
            duplicate_kept_id=dup_kept,
        )

        # §14.6 all-author cross-arm overlap check (PII-free output)
        contam = author_graph.check_preprint(
            assigned_arm=arm,
            tei_authors=tei.get("authors") if isinstance(tei.get("authors"), list) else [],
            raw_preprint=p.get("raw"),
            email_candidates=p.get("author_email_candidates") if isinstance(p.get("author_email_candidates"), list) else None,
        )

        distinct_origs = sorted({tp.original_doi for tp in res.pairs})
        has_failed_rep = any(tp.outcome_label == "failed" for tp in res.pairs)
        has_any_label = any(bool(tp.outcome_label) for tp in res.pairs)
        s3_key = s3_tei_keys.get(oid, "")

        tei_authors_list = tei.get("authors") if isinstance(tei.get("authors"), list) else []
        surnames_clean = []
        for au in tei_authors_list[:8]:
            parts = str(au or "").strip().split()
            if parts:
                surnames_clean.append(parts[-1])

        cohort_row = {
            "osf_id": oid,
            "base_osf_id": base_id,
            "version": ver if ver is not None else p.get("version", ""),
            "provider_id": provider_id,
            "server_collapsed": server_collapsed,
            "arm": arm,
            "cluster_id": str(a.get("cluster_id") or ""),
            "matched_cluster_ids": ";".join(str(x) for x in (a.get("matched_cluster_ids") or [])),
            "assigned_at": str(a.get("assigned_at") or ""),
            "assignment_run_id": str(a.get("run_id") or ""),
            "date_created": str(p.get("date_created") or ""),
            "date_published": str(p.get("date_published") or ""),
            "date_modified": str(p.get("date_modified") or ""),
            "baseline_pub_doi": normalize_doi(p.get("doi")),
            "baseline_preprint_doi": normalize_doi(links.get("preprint_doi")),
            "osf_html_url": str(links.get("html") or f"https://osf.io/{base_id}/"),
            "title": " ".join(str(p.get("title") or tei.get("title") or "").split()),
            "baseline_author_surnames": "; ".join(surnames_clean),
            "contactable_email_count": int(a.get("contactable_email_count") or 0),
            "total_references": len(refs),
            "team_size": contam.team_size,
            "email_sent": bool(p.get("email_sent") is True),
            "email_sent_at": str(p.get("email_sent_at") or ""),
            "email_archive_verified": bool(p.get("email_originals")),
            "email_recipient_count": _recipient_count(p.get("email_recipient")),
            "email_archive_audit_status": str(p.get("email_archive_audit_status") or ""),
            "queue_email": str(p.get("queue_email") or ""),
            "manual_review_hold": bool(p.get("manual_review_hold") is True),
            "manual_review_reason": str(p.get("manual_review_reason") or ""),
            "citation_validation_pending": bool(p.get("flora_citation_validation_pending") is True) or res.has_pending_validation_ref,
            "baseline_target_count": len(distinct_origs),
            "baseline_replication_count": len(res.pairs),
            "has_failed_replication": has_failed_rep,
            "has_all_replication_labels": has_any_label and all(bool(tp.outcome_label) for tp in res.pairs),
            "has_multiple_targets": len(distinct_origs) > 1,
            "target_evidence_source": res.evidence_source,
            "payload_vs_db_diff": res.payload_vs_db_diff,
            "payload_diff_note": res.payload_diff_note,
            "self_replication_detected": res.self_replication_detected,
            "self_replication_only": res.self_replication_only,
            "possible_self_title_match": res.possible_self_title_match,
            "baseline_exclusion_flag": is_excl,
            "baseline_exclusion_reason": excl_reason,
            "duplicate_kept_osf_id": dup_kept or "",
            "db_excluded_flag": bool(p.get("excluded") is True),
            "db_excluded_reason": str(p.get("excluded_reason") or ""),
            "reconstructed_note": res.reconstructed_note,
            "cross_arm_all_author_overlap": contam.cross_arm_all_author_overlap,
            "opposite_arm_cluster_count": contam.opposite_arm_cluster_count,
            "opposite_arm_cluster_ids": ";".join(contam.opposite_arm_cluster_ids),
            "s3_tei_available": bool(s3_key),
            "s3_tei_key": s3_key,
        }
        cohort_rows.append(cohort_row)

        if (
            is_excl
            or (res.payload_vs_db_diff and str(a.get("assigned_at") or "")[:10] != "2026-03-06")
            or res.possible_self_title_match
            or cohort_row["citation_validation_pending"]
            or cohort_row["manual_review_hold"]
            or (arm == "treatment" and not cohort_row["email_archive_verified"])
            or res.evidence_source == "db_flora_refs_email_parse_fallback"
        ):
            audit_exceptions.append(cohort_row)

        for tp in res.pairs:
            pair_rows.append(
                {
                    "osf_id": tp.osf_id,
                    "base_osf_id": base_id,
                    "arm": arm,
                    "original_doi": tp.original_doi,
                    "replication_doi": tp.replication_doi,
                    "outcome_label": tp.outcome_label,
                    "ref_id": tp.ref_id,
                    "citation_validation_status": tp.citation_validation_status,
                    "evidence_source": tp.evidence_source,
                    "in_sent_email": tp.in_sent_email,
                    "in_db_refs": tp.in_db_refs,
                    "possible_self_title_match": tp.possible_self_title_match,
                }
            )

        for r in sorted(refs, key=lambda x: str(x.get("ref_id") or "")):
            ref_rows.append(
                {
                    "osf_id": oid,
                    "base_osf_id": base_id,
                    "phase": "baseline",
                    "ref_id": str(r.get("ref_id") or ""),
                    "doi": normalize_doi(r.get("doi")),
                    "doi_source": str(r.get("doi_source") or ""),
                    "doi_checked_at": str(r.get("doi_checked_at") or ""),
                    "year": str(r.get("year") or ""),
                    "journal": " ".join(str(r.get("journal") or "").split()),
                    "title": " ".join(str(r.get("title") or "").split()),
                    "raw_citation": " ".join(str(r.get("raw_citation") or "").split()),
                    "flora_replication_cited": "" if r.get("flora_replication_cited") is None else bool(r.get("flora_replication_cited")),
                    "flora_ref_pairs_count": len(r.get("flora_ref_pairs") or []),
                    "citation_validation_status": str(r.get("citation_validation_status") or ""),
                    "citation_distance": "" if r.get("citation_distance") is None else str(r.get("citation_distance")),
                }
            )

    # 9. Build screening ledger for preprint-level & version-level CONSORT counts
    screening_rows: List[Dict[str, Any]] = []
    if not args.skip_screening_ledger:
        print("  Scanning projected prod_preprints for CONSORT screening ledger...")
        all_pre_proj = _scan_all(
            ddb.Table(t_preprints_name),
            projection=(
                "osf_id, provider_id, date_created, excluded, excluded_reason, excluded_stage, "
                "queue_pdf, queue_grobid, queue_extract, flora_eligible, "
                "author_email_candidates, trial_assignment_status, trial_arm"
            ),
        )
        seen_ids = set()
        assign_lookup = {str(r["preprint_id"]): r for r in assign_rows}
        for p in all_pre_proj:
            oid = str(p.get("osf_id") or "")
            if not oid:
                continue
            seen_ids.add(oid)
            base_id, ver = parse_osf_id(oid)
            arow = assign_lookup.get(oid, {})
            ex_row = excl_by_id.get(oid, {})
            screening_rows.append(
                {
                    "osf_id": oid,
                    "base_osf_id": base_id,
                    "version": ver if ver is not None else "",
                    "source_table": "preprints",
                    "provider_id": str(p.get("provider_id") or "").lower(),
                    "date_created": str(p.get("date_created") or ""),
                    "excluded": bool(p.get("excluded") is True),
                    "excluded_reason": str(p.get("excluded_reason") or (ex_row.get("exclusion_reason") if p.get("excluded") is True else "") or ""),
                    "excluded_stage": str(p.get("excluded_stage") or (ex_row.get("exclusion_stage") if p.get("excluded") is True else "") or ""),
                    "queue_pdf": str(p.get("queue_pdf") or ""),
                    "queue_grobid": str(p.get("queue_grobid") or ""),
                    "queue_extract": str(p.get("queue_extract") or ""),
                    "flora_eligible": "" if p.get("flora_eligible") is None else bool(p.get("flora_eligible")),
                    "has_contacts": bool(p.get("author_email_candidates")),
                    "assignment_status": str(arow.get("status") or p.get("trial_assignment_status") or ""),
                    "assignment_arm": str(arow.get("arm") or p.get("trial_arm") or ""),
                    "assignment_reason": str(arow.get("reason") or ""),
                }
            )
        # Include preprints that exist ONLY in excluded_preprints (deleted/not in prod_preprints)
        for oid, ex_row in excl_by_id.items():
            if oid in seen_ids:
                continue
            base_id, ver = parse_osf_id(oid)
            arow = assign_lookup.get(oid, {})
            screening_rows.append(
                {
                    "osf_id": oid,
                    "base_osf_id": base_id,
                    "version": ver if ver is not None else "",
                    "source_table": "excluded_only",
                    "provider_id": "",
                    "date_created": "",
                    "excluded": True,
                    "excluded_reason": str(ex_row.get("exclusion_reason") or ""),
                    "excluded_stage": str(ex_row.get("exclusion_stage") or ""),
                    "queue_pdf": "",
                    "queue_grobid": "",
                    "queue_extract": "",
                    "flora_eligible": "",
                    "has_contacts": False,
                    "assignment_status": str(arow.get("status") or ""),
                    "assignment_arm": str(arow.get("arm") or ""),
                    "assignment_reason": str(arow.get("reason") or ""),
                }
            )
        screening_rows.sort(key=lambda r: r["osf_id"])
        print(f"  Screening ledger rows: {len(screening_rows):,} ({len({r['base_osf_id'] for r in screening_rows}):,} distinct base OSF IDs)")

    # 10. Check AWS backup inventory (read-only)
    backup_summaries: List[Dict[str, Any]] = []
    try:
        for b in client.list_backups(BackupType="ALL").get("BackupSummaries", []):
            backup_summaries.append(
                {
                    "table_name": b.get("TableName"),
                    "backup_name": b.get("BackupName"),
                    "created_at": str(b.get("BackupCreationDateTime") or ""),
                    "status": b.get("BackupStatus"),
                }
            )
    except Exception:
        pass

    # 11. Write outputs
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    cohort_fields = list(cohort_rows[0].keys()) if cohort_rows else []
    pair_fields = [
        "osf_id", "base_osf_id", "arm", "original_doi", "replication_doi", "outcome_label",
        "ref_id", "citation_validation_status", "evidence_source", "in_sent_email",
        "in_db_refs", "possible_self_title_match",
    ]
    ref_fields = [
        "osf_id", "base_osf_id", "phase", "ref_id", "doi", "doi_source", "doi_checked_at",
        "year", "journal", "title", "raw_citation", "flora_replication_cited",
        "flora_ref_pairs_count", "citation_validation_status", "citation_distance",
    ]
    screening_fields = [
        "osf_id", "base_osf_id", "version", "source_table", "provider_id", "date_created",
        "excluded", "excluded_reason", "excluded_stage", "queue_pdf", "queue_grobid",
        "queue_extract", "flora_eligible", "has_contacts", "assignment_status",
        "assignment_arm", "assignment_reason",
    ]

    n_cohort = _write_csv(out_dir / "cohort.csv", cohort_fields, cohort_rows)
    n_pairs = _write_csv(out_dir / "baseline_pairs.csv", pair_fields, pair_rows)
    n_refs = _write_csv(out_dir / "baseline_references.csv", ref_fields, ref_rows)
    n_screen = _write_csv(out_dir / "screening_ledger.csv", screening_fields, screening_rows) if screening_rows else 0

    # Summary metadata
    eligible_cohort = [r for r in cohort_rows if not r["baseline_exclusion_flag"]]
    meta = {
        "exported_at_utc": exported_at,
        "region": region,
        "counts": {
            "assignments_assigned_raw": len(cohort_rows),
            "assignments_randomisation_excluded": len(rand_excluded_rows),
            "assignments_eligible_baseline": len(eligible_cohort),
            "eligible_by_arm": dict(Counter(r["arm"] for r in eligible_cohort)),
            "eligible_clusters_by_arm": {
                arm: len({r["cluster_id"] for r in eligible_cohort if r["arm"] == arm})
                for arm in ("treatment", "control")
            },
            "baseline_exclusions_by_arm_reason": {
                f"{arm}:{reason}": cnt
                for (arm, reason), cnt in Counter(
                    (r["arm"], r["baseline_exclusion_reason"])
                    for r in cohort_rows
                    if r["baseline_exclusion_flag"]
                ).items()
            },
            "baseline_pairs_rows": n_pairs,
            "baseline_references_rows": n_refs,
            "screening_ledger_rows": n_screen,
            "screening_distinct_base_osf_ids": len({r["base_osf_id"] for r in screening_rows}),
            "suppression_counts": dict(Counter(str(r.get("reason") or "unknown") for r in supp_rows)),
            "cross_arm_all_author_overlap_eligible": dict(
                Counter(r["arm"] for r in eligible_cohort if r["cross_arm_all_author_overlap"])
            ),
            "s3_tei_available_eligible": sum(1 for r in eligible_cohort if r["s3_tei_available"]),
        },
        "server_collapsed_map": server_map,
        "sync_state": json_safe(sync_rows),
        "aws_on_demand_backups": backup_summaries,
    }
    (out_dir / "baseline_metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    # 11b. Write blinded baseline review queue (NO arm or cluster_id!) for pending validation & unlinked self-rep candidates
    blinded_rows: List[Dict[str, Any]] = []
    for r in cohort_rows:
        if r["baseline_exclusion_flag"]:
            continue
        oid = r["osf_id"]
        if r["citation_validation_pending"]:
            for ref in refs_by_id.get(oid, []):
                if str(ref.get("citation_validation_status") or "").strip().lower() == "pending_review":
                    blinded_rows.append(
                        {
                            "osf_id": oid,
                            "review_type": "citation_validation_pending",
                            "preprint_title": r["title"],
                            "ref_id": str(ref.get("ref_id") or ""),
                            "original_doi": normalize_doi(ref.get("doi")),
                            "replication_doi": ";".join(
                                normalize_doi(p.get("doi_r") or p.get("doi"))
                                for p in (ref.get("flora_ref_pairs") or [])
                                if isinstance(p, Mapping)
                            ),
                            "detail_1": " ".join(str(ref.get("raw_citation") or "").split())[:260],
                            "detail_2": " ".join(str(ref.get("citation_apa_resolved") or "").split())[:260],
                            "citation_distance": str(ref.get("citation_distance") or ""),
                            "reviewer_decision": "",  # Fill: approve_match | reject_match
                            "reviewer_notes": "",
                        }
                    )
        if r["possible_self_title_match"]:
            for tp in [p for p in pair_rows if p["osf_id"] == oid and p["possible_self_title_match"]]:
                meta_hit = combined_lookup.get((tp["original_doi"], tp["replication_doi"]), {})
                blinded_rows.append(
                    {
                        "osf_id": oid,
                        "review_type": "possible_unlinked_self_replication",
                        "preprint_title": r["title"],
                        "ref_id": tp["ref_id"],
                        "original_doi": tp["original_doi"],
                        "replication_doi": tp["replication_doi"],
                            "detail_1": meta_hit.get("title_r", ""),
                            "detail_2": meta_hit.get("apa_ref_r", ""),
                        "citation_distance": "",
                        "reviewer_decision": "",  # Fill: confirm_self_replication | not_self
                        "reviewer_notes": "",
                    }
                )
    blinded_path = out_dir / "manual_review_baseline_blinded.csv"
    if not blinded_path.exists():
        _write_csv(
            blinded_path,
            [
                "osf_id", "review_type", "preprint_title", "ref_id", "original_doi",
                "replication_doi", "detail_1", "detail_2", "citation_distance",
                "reviewer_decision", "reviewer_notes",
            ],
            blinded_rows,
        )

    # 12. Write human-readable baseline audit report
    report = _render_audit_report(
        exported_at=exported_at,
        cohort_rows=cohort_rows,
        eligible_cohort=eligible_cohort,
        rand_excluded_rows=rand_excluded_rows,
        screening_rows=screening_rows,
        audit_exceptions=audit_exceptions,
        backup_summaries=backup_summaries,
    )
    (out_dir / "baseline_audit_report.md").write_text(report, encoding="utf-8")

    print(f"[01_export_baseline] Done. Wrote {n_cohort} cohort, {n_pairs} pair, {n_refs} ref, {n_screen} screening rows to {out_dir}")


def _render_audit_report(
    *,
    exported_at: str,
    cohort_rows: Sequence[Mapping[str, Any]],
    eligible_cohort: Sequence[Mapping[str, Any]],
    rand_excluded_rows: Sequence[Mapping[str, Any]],
    screening_rows: Sequence[Mapping[str, Any]],
    audit_exceptions: Sequence[Mapping[str, Any]],
    backup_summaries: Sequence[Mapping[str, Any]],
) -> str:
    by_arm_raw = Counter(r["arm"] for r in cohort_rows)
    by_arm_elig = Counter(r["arm"] for r in eligible_cohort)
    excl_counts = Counter((r["arm"], r["baseline_exclusion_reason"]) for r in cohort_rows if r["baseline_exclusion_flag"])
    ev_counts = Counter((r["arm"], r["target_evidence_source"]) for r in eligible_cohort)
    server_counts = Counter((r["server_collapsed"], r["arm"]) for r in eligible_cohort)
    contam_counts = Counter(r["arm"] for r in eligible_cohort if r["cross_arm_all_author_overlap"])
    sent_verified = sum(1 for r in eligible_cohort if r["arm"] == "treatment" and r["email_archive_verified"])
    elig_treat = by_arm_elig["treatment"]
    s3_ok = sum(1 for r in eligible_cohort if r["s3_tei_available"])
    missing_labels = sum(1 for r in eligible_cohort if not r["has_all_replication_labels"])
    payload_diffs = [r for r in cohort_rows if r["payload_vs_db_diff"]]
    day1_payload_diffs = [r for r in payload_diffs if str(r.get("assigned_at", ""))[:10] == "2026-03-06"]
    post_day1_payload_diffs = [r for r in payload_diffs if str(r.get("assigned_at", ""))[:10] != "2026-03-06"]
    possible_self_titles = [r for r in eligible_cohort if r["possible_self_title_match"]]
    pending_val = [r for r in eligible_cohort if r["citation_validation_pending"]]

    lines = [
        "# FLoRA-Notify Baseline Export & Audit Report",
        f"*Exported (read-only): `{exported_at}`*",
        "",
        "## 1. Cohort Reconciliation",
        "",
        "| Stage / Metric | Treatment | Control | Total |",
        "|---|---:|---:|---:|",
        f"| Raw assigned records (`prod_trial_preprint_assignments`) | {by_arm_raw['treatment']:,} | {by_arm_raw['control']:,} | {len(cohort_rows):,} |",
        f"| Randomisation-excluded (`cross_arm_author_overlap`) | — | — | {len(rand_excluded_rows):,} |",
        f"| **Baseline-eligible analysis cohort (pre-follow-up)** | **{by_arm_elig['treatment']:,}** | **{by_arm_elig['control']:,}** | **{len(eligible_cohort):,}** |",
        f"| Distinct author clusters (eligible) | {len({r['cluster_id'] for r in eligible_cohort if r['arm']=='treatment'}):,} | {len({r['cluster_id'] for r in eligible_cohort if r['arm']=='control'}):,} | {len({r['cluster_id'] for r in eligible_cohort}):,} |",
        f"| Archive-verified sent emails (eligible treatment) | {sent_verified:,} / {elig_treat:,} | 0 | {sent_verified:,} |",
        f"| All-author cross-arm overlap (§14.6 sensitivity flag) | {contam_counts['treatment']:,} | {contam_counts['control']:,} | {sum(contam_counts.values()):,} |",
        f"| S3 baseline TEI XML retained | {sum(1 for r in eligible_cohort if r['arm']=='treatment' and r['s3_tei_available']):,} | {sum(1 for r in eligible_cohort if r['arm']=='control' and r['s3_tei_available']):,} | {s3_ok:,} / {len(eligible_cohort):,} |",
        "",
    ]

    if screening_rows:
        n_ver = len(screening_rows)
        n_base = len({r["base_osf_id"] for r in screening_rows})
        lines.extend(
            [
                f"Screening ledger: **{n_ver:,}** version-level records across **{n_base:,}** distinct base OSF preprints.",
                "",
            ]
        )

    lines.extend(["## 2. Baseline / Post-Allocation Exclusions", ""])
    if excl_counts:
        lines.extend(["| Arm | Reason | Count |", "|---|---|---:|"])
        for (arm, reason), cnt in sorted(excl_counts.items()):
            lines.append(f"| {arm} | `{reason}` | {cnt} |")
    else:
        lines.append("None.")

    lines.extend(["", "## 3. Target Evidence Sources (Eligible Cohort)", "", "| Arm | Evidence source | Count |", "|---|---|---:|"])
    for (arm, src), cnt in sorted(ev_counts.items()):
        lines.append(f"| {arm} | `{src}` | {cnt:,} |")

    lines.extend(["", "## 4. Collapsed Preprint Server Balance (Eligible Cohort)", "", "| Collapsed server | Treatment | Control | Total |", "|---|---:|---:|---:|"])
    for srv in sorted({s for s, _ in server_counts}):
        t_n = server_counts[(srv, "treatment")]
        c_n = server_counts[(srv, "control")]
        lines.append(f"| `{srv}` | {t_n:,} | {c_n:,} | {t_n + c_n:,} |")

    lines.extend(["", "## 5. Items Requiring Review / Notes Before Data Lock", ""])
    lines.append(f"- **Eligible preprints missing ≥1 replication outcome label:** {missing_labels}")
    lines.append(
        f"- **Sent treatment payload vs DB target diffs:** {len(payload_diffs)} total "
        f"({len(day1_payload_diffs)} on Day 1 `2026-03-06` where DB `flora_ref_pairs` were not populated on already-sent rows, cleanly resolved via `email_originals`; "
        f"**{len(post_day1_payload_diffs)}** after Day 1)"
    )
    lines.append(f"- **Possible unlinked self-replication (title-similarity screen, both arms):** {len(possible_self_titles)} (written blind to `manual_review_baseline_blinded.csv`)")
    lines.append(f"- **Eligible preprints still flagged `citation_validation_pending`:** {len(pending_val)} ({', '.join(r['osf_id'] for r in pending_val) or 'none'}; written blind to `manual_review_baseline_blinded.csv`)")
    lines.append(f"- **AWS on-demand backups found:** {len(backup_summaries)}")
    for b in backup_summaries:
        lines.append(f"  - `{b['table_name']}` · `{b['backup_name']}` ({b['created_at'][:19]}, {b['status']})")

    if post_day1_payload_diffs:
        lines.extend(["", "### Post-Day-1 Sent Email Payload vs DB Differences", "", "| OSF ID | Arm | Excluded? | Diff detail |", "|---|---|---|---|"])
        for r in post_day1_payload_diffs:
            lines.append(f"| `{r['osf_id']}` | {r['arm']} | {r['baseline_exclusion_reason'] or 'No'} | `{r['payload_diff_note']}` |")

    if possible_self_titles:
        lines.extend(["", "### Possible Unlinked Self-Replication Matches (Review Blind)", "", "| OSF ID | Arm | Preprint title |", "|---|---|---|"])
        for r in possible_self_titles:
            lines.append(f"| `{r['osf_id']}` | {r['arm']} | {r['title'][:100]} |")

    lines.extend(["", "### Complete Exception & Anomaly Table", "", "| OSF ID | Arm | Assigned | Sent/Verified | Excluded reason | Evidence | Notes |", "|---|---|---|---|---|---|---|"])
    for r in audit_exceptions:
        notes_parts = []
        if r["duplicate_kept_osf_id"]:
            notes_parts.append(f"dup_of={r['duplicate_kept_osf_id']}")
        if r["manual_review_hold"]:
            notes_parts.append(f"hold:{r['manual_review_reason']}")
        if r["citation_validation_pending"]:
            notes_parts.append("validation_pending")
        if r["payload_vs_db_diff"]:
            notes_parts.append("payload_vs_db_diff")
        if r["possible_self_title_match"]:
            notes_parts.append("possible_self_title")
        if r["reconstructed_note"]:
            notes_parts.append(r["reconstructed_note"])
        sent_lbl = f"{r['email_sent']}/{r['email_archive_verified']}"
        lines.append(
            f"| `{r['osf_id']}` | {r['arm']} | {r['assigned_at'][:10]} | {sent_lbl} | "
            f"`{r['baseline_exclusion_reason'] or 'active'}` | `{r['target_evidence_source']}` | "
            f"{'; '.join(notes_parts)[:140]} |"
        )
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
