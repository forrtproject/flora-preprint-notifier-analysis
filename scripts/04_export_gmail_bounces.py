#!/usr/bin/env python3
"""Private, read-only Gmail IMAP + DynamoDB suppression join -> PII-free bounce flags.

Connects read-only to Gmail (``flora@replications.forrt.org``) and DynamoDB to join
Delivery Status Notifications (bounces) and unsubscribes to assigned treatment preprints
purely in memory. NEVER prints or writes any recipient email address or message body.

Writes PII-free ``data/baseline/email_delivery_flags.csv``:
  - osf_id, recipient_count, bounced_recipient_count,
    all_recipients_bounced, any_recipient_bounced,
    unsubscribed_recipient_count, suppression_matched_count,
    bounce_source
"""
from __future__ import annotations

import argparse
import csv
import email
import imaplib
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Set

import boto3
from botocore.config import Config
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_NOTIFIER_ENV = REPO_ROOT.parent / "flora_preprint_notifier" / ".env"

EMAIL_EXTRACT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _recipient_list(value: Any) -> List[str]:
    if isinstance(value, (list, tuple, set)):
        parts = value
    elif value:
        parts = str(value).split(",")
    else:
        parts = []
    seen: Set[str] = set()
    out: List[str] = []
    for p in parts:
        addr = str(p).strip().lower()
        if addr and addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def _scan_all(table, projection: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    kwargs: Dict[str, Any] = {"ProjectionExpression": projection}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _fetch_bounced_addresses_from_gmail(*, since: str = "01-Mar-2026") -> Set[str]:
    """Scan Gmail INBOX / All Mail read-only for DSN bounce notices and return bounced addresses in memory."""
    sender = os.environ.get("GMAIL_SENDER_ADDRESS", "flora@replications.forrt.org").strip().lower()
    password = os.environ.get("GMAIL_APP_PASSWORD", "")
    if not password:
        return set()

    bounced: Set[str] = set()
    client = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        client.login(sender, password)
        for mailbox in ('"[Gmail]/All Mail"', "INBOX"):
            status, _ = client.select(mailbox, readonly=True)
            if status == "OK":
                break
        else:
            return bounced

        # Search for Delivery Status Notifications / mailer-daemon messages
        uids: Set[bytes] = set()
        for query in (
            f'(SINCE "{since}" FROM "mailer-daemon")',
            f'(SINCE "{since}" SUBJECT "Delivery Status Notification")',
            f'(SINCE "{since}" SUBJECT "Undeliverable")',
        ):
            st, data = client.uid("search", None, query)
            if st == "OK" and data and data[0]:
                uids.update(data[0].split())

        uid_list = sorted(uids)
        for start in range(0, len(uid_list), 50):
            chunk = b",".join(uid_list[start : start + 50]).decode()
            st, parts = client.uid("fetch", chunk, "(BODY.PEEK[])")
            if st != "OK":
                continue
            for part in parts or []:
                if not isinstance(part, tuple) or len(part) < 2:
                    continue
                msg = email.message_from_bytes(part[1])
                # Prefer RFC 3464 delivery-status headers, then fallback to body regex
                dsn_hits: Set[str] = set()
                for sub in msg.walk():
                    ctype = sub.get_content_type()
                    payload = sub.get_payload(decode=True)
                    text = payload.decode(sub.get_content_charset() or "utf-8", errors="replace") if payload else ""
                    if ctype == "message/delivery-status":
                        for line in text.splitlines():
                            low = line.lower()
                            if low.startswith("final-recipient:") or low.startswith("original-recipient:"):
                                dsn_hits.update(m.lower() for m in EMAIL_EXTRACT_RE.findall(line))
                if not dsn_hits:
                    for header in ("X-Failed-Recipients",):
                        val = msg.get(header, "")
                        dsn_hits.update(m.lower() for m in EMAIL_EXTRACT_RE.findall(val))
                for addr in dsn_hits:
                    if addr != sender and "mailer-daemon" not in addr and "postmaster@" not in addr:
                        bounced.add(addr)
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return bounced


def main() -> None:
    parser = argparse.ArgumentParser(description="Export PII-free per-preprint bounce/unsubscribe flags (read-only).")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_NOTIFIER_ENV)
    parser.add_argument("--baseline-dir", type=Path, default=REPO_ROOT / "data" / "baseline")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "data" / "baseline" / "email_delivery_flags.csv")
    parser.add_argument("--skip-gmail", action="store_true", help="Use DynamoDB prod_email_suppression only")
    args = parser.parse_args()

    if args.env_file.exists():
        load_dotenv(args.env_file, override=False)

    region = os.getenv("AWS_REGION", "eu-north-1")
    ddb = boto3.resource("dynamodb", region_name=region, config=Config(retries={"max_attempts": 10, "mode": "standard"}))

    # Load assigned IDs from cohort.csv
    cohort_path = args.baseline_dir / "cohort.csv"
    with cohort_path.open("r", encoding="utf-8", newline="") as fh:
        cohort_rows = list(csv.DictReader(fh))
    assigned_ids = [r["osf_id"] for r in cohort_rows]

    # Fetch email_recipient in memory only (never written out)
    t_pre = ddb.Table(os.environ.get("DDB_TABLE_PREPRINTS", "prod_preprints"))
    t_supp = ddb.Table(os.environ.get("DDB_TABLE_EMAIL_SUPPRESSION", "prod_email_suppression"))

    supp_items = _scan_all(t_supp, "email, reason")
    supp_bounced = {
        str(x.get("email") or "").strip().lower()
        for x in supp_items
        if "bounce" in str(x.get("reason") or "").lower()
    }
    supp_unsub = {
        str(x.get("email") or "").strip().lower()
        for x in supp_items
        if "unsub" in str(x.get("reason") or "").lower()
    }
    supp_all = {str(x.get("email") or "").strip().lower() for x in supp_items if x.get("email")}

    gmail_bounced: Set[str] = set()
    if not args.skip_gmail:
        try:
            gmail_bounced = _fetch_bounced_addresses_from_gmail()
        except Exception as exc:
            print(f"[04_export_gmail_bounces] Gmail IMAP skipped ({type(exc).__name__}); using DynamoDB suppression table only")

    all_bounced = supp_bounced | gmail_bounced
    bounce_source = "gmail_dsn_and_suppression" if gmail_bounced else "dynamodb_suppression_only"

    # Batch-get email_recipient from prod_preprints (in memory only)
    client = boto3.client("dynamodb", region_name=region, config=Config(retries={"max_attempts": 10, "mode": "standard"}))
    from boto3.dynamodb.types import TypeDeserializer
    deser = TypeDeserializer()
    recip_by_osf: Dict[str, List[str]] = {}
    pre_name = os.environ.get("DDB_TABLE_PREPRINTS", "prod_preprints")
    for start in range(0, len(assigned_ids), 100):
        chunk = assigned_ids[start : start + 100]
        pending: Dict[str, Any] = {
            pre_name: {
                "Keys": [{"osf_id": {"S": oid}} for oid in chunk],
                "ProjectionExpression": "osf_id, email_recipient",
            }
        }
        while pending:
            resp = client.batch_get_item(RequestItems=pending)
            for item in resp.get("Responses", {}).get(pre_name, []):
                py = {k: deser.deserialize(v) for k, v in item.items()}
                recip_by_osf[str(py["osf_id"])] = _recipient_list(py.get("email_recipient"))
            pending = resp.get("UnprocessedKeys") or {}

    out_rows: List[Dict[str, Any]] = []
    for r in cohort_rows:
        oid = r["osf_id"]
        recips = recip_by_osf.get(oid, [])
        n_rec = len(recips)
        n_bounced = sum(1 for a in recips if a in all_bounced)
        n_unsub = sum(1 for a in recips if a in supp_unsub)
        n_supp = sum(1 for a in recips if a in supp_all)
        out_rows.append(
            {
                "osf_id": oid,
                "recipient_count": n_rec,
                "bounced_recipient_count": n_bounced,
                "all_recipients_bounced": (n_rec > 0 and n_bounced == n_rec),
                "any_recipient_bounced": (n_bounced > 0),
                "unsubscribed_recipient_count": n_unsub,
                "suppression_matched_count": n_supp,
                "bounce_source": bounce_source,
            }
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "osf_id", "recipient_count", "bounced_recipient_count",
        "all_recipients_bounced", "any_recipient_bounced",
        "unsubscribed_recipient_count", "suppression_matched_count", "bounce_source",
    ]
    with args.out.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)

    all_b = sum(1 for x in out_rows if x["all_recipients_bounced"])
    any_b = sum(1 for x in out_rows if x["any_recipient_bounced"])
    any_u = sum(1 for x in out_rows if x["unsubscribed_recipient_count"] > 0)
    print(
        f"[04_export_gmail_bounces] Wrote {len(out_rows)} PII-free rows -> {args.out} "
        f"(source={bounce_source}, all_bounced_preprints={all_b}, any_bounced_preprints={any_b}, unsub_preprints={any_u})"
    )


if __name__ == "__main__":
    main()
