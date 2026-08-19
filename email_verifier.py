#!/usr/bin/env python3
"""
OFFLINE email pre-filter — no DNS, no MX, no SMTP, no network at all.

Purpose: cut your paid-verifier (NeverBounce / Reoon) bill. Those tools charge
one credit per address, so anything you can reject for free here is money saved.
This script removes the records not worth a credit and hands you a clean list.

Offline checks (instant, runs anywhere, never gets your IP blocked):
  1. Extract + clean    pull real emails out of messy cells:
                        "+info@x:info@x", "?sales@x", "000sales@x", multi/row
  2. Syntax             RFC-ish format, length, valid TLD
  3. Disposable         temp-mail domains (mailinator, etc.)
  4. Role flag          info@, sales@ ...  (flagged, NOT rejected)
  5. Dedupe             unique addresses only — incl. Gmail dot/+tag aliases
                        (john.doe+x@gmail.com == johndoe@gmail.com = 1 credit)

Two buckets:
  clean      -> SEND THESE to the paid tool (worth a credit)
  rejected   -> DO NOT send (bad syntax / disposable / duplicate) = credits saved

Usage:
  # single address
  python email_verifier.py --email someone@example.com

  # annotate a CSV (all original columns kept, vr_* columns appended)
  python email_verifier.py -i in.csv -o out.csv

  # split into separate clean / rejected files, chunked, all columns kept
  python email_verifier.py -i in.csv -o out.csv --split-buckets

No third-party dependencies required.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, asdict


# --------------------------------------------------------------------------- #
# Reference data
# --------------------------------------------------------------------------- #

# Pull any email-shaped substrings out of a messy cell.
EMAIL_FINDER = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+"
)

# Stricter validation on an already-extracted candidate.
SYNTAX_RE = re.compile(
    r"^(?=.{1,254}$)"
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~\-]+"
    r"(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~\-]+)*"
    r"@"
    r"(?=.{1,253}$)"
    r"[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)+$"
)

# A real TLD is alphabetic (com, in, xyz) or punycode (xn--...). Reject the rest
# (e.g. user@host.123) — those just waste a credit.
TLD_RE = re.compile(r"^(?:[A-Za-z]{2,24}|xn--[A-Za-z0-9]+)$")

# Real TLD set (bundled from IANA) — used to REPAIR emails that have trailing
# text glued onto a valid TLD, e.g. "gmail.comwhatsapp" -> "gmail.com". Having
# the full list is what makes repair safe: ".community"/".company"/".agency" are
# real TLDs, so they're never wrongly shortened to ".com".
_TLDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tlds.txt")

# Fallback if the bundled file is missing — the most common TLDs so repair still
# works for the frequent cases (kept intentionally broad for business domains).
_FALLBACK_TLDS = {
    "com", "net", "org", "co", "io", "in", "us", "uk", "au", "ca", "de", "fr",
    "nl", "es", "it", "eu", "info", "biz", "me", "dev", "app", "xyz", "online",
    "site", "store", "shop", "tech", "agency", "company", "community", "email",
    "live", "world", "digital", "marketing", "solutions", "services", "group",
    "edu", "gov", "gmail", "co.uk", "com.au",
}


def _load_tlds(path: str = _TLDS_FILE) -> set:
    try:
        with open(path, encoding="utf-8") as f:
            tlds = {ln.strip().lower() for ln in f
                    if ln.strip() and not ln.lstrip().startswith("#")}
        return tlds or set(_FALLBACK_TLDS)
    except OSError:
        return set(_FALLBACK_TLDS)


VALID_TLDS = _load_tlds()

ROLE_LOCALS = {
    "info", "sales", "support", "admin", "administrator", "contact", "help",
    "office", "hello", "hi", "team", "billing", "accounts", "accounting",
    "marketing", "noreply", "no-reply", "donotreply", "postmaster", "webmaster",
    "hostmaster", "abuse", "enquiries", "enquiry", "inquiry", "inquiries",
    "careers", "jobs", "hr", "press", "media", "service", "services", "orders",
    "order", "shop", "store", "customerservice", "feedback", "general",
}

# Role local-parts that are NOT worth a paid-verifier credit — noreply boxes,
# billing/legal/abuse desks, etc. When role-rejection is enabled these are moved
# to the rejected bucket (credits saved). This is EDITABLE: it defaults to the
# list below but load_reject_roles() reads role_blocklist.txt if present, so the
# GUI (or you) can add/remove entries without touching code.
#
# NOTE: kept deliberately narrower than ROLE_LOCALS — common business contacts
# like info@ / sales@ / contact@ / support@ / hello@ are NOT here, so they are
# still sent to the paid tool.
DEFAULT_REJECT_ROLE_LOCALS = {
    "abuse", "accounting", "administrator", "affiliate", "affiliates", "api",
    "apps", "billing", "bookings", "bounce", "career", "careers", "compliance",
    "complaints", "dns", "do-not-reply", "donotreply", "finance", "helpdesk",
    "hosting", "inquiries", "inquiry", "invoice", "invoices", "legal",
    "marketing", "media", "newsletter", "newsletters", "noreply", "no-reply",
    "notification", "notifications", "orders", "payment", "payments", "payroll",
    "postmaster", "press", "privacy", "receipts", "refund", "refunds", "returns",
    "root", "salesforce", "security", "spam", "sysadmin", "system",
    "unsubscribe", "webmaster",
}

ROLE_BLOCKLIST_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "role_blocklist.txt")


def load_reject_roles(path: str = ROLE_BLOCKLIST_FILE) -> set:
    """Role local-parts to reject. Reads `path` (one per line, '#' comments) if
    it exists, otherwise returns the built-in defaults."""
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                roles = {ln.strip().lower() for ln in f
                         if ln.strip() and not ln.lstrip().startswith("#")}
            if roles:
                return roles
        except OSError:
            pass
    return set(DEFAULT_REJECT_ROLE_LOCALS)


def save_reject_roles(roles, path: str = ROLE_BLOCKLIST_FILE) -> None:
    """Persist the reject-role list (sorted, one per line)."""
    cleaned = sorted({str(r).strip().lower() for r in roles if str(r).strip()})
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Role local-parts rejected before the paid verifier "
                "(credits saved).\n# One per line. Edit freely or delete this "
                "file to restore defaults.\n")
        f.write("\n".join(cleaned) + "\n")

# Gmail (and a few others) ignore dots and +tags in the local part, so those are
# the SAME inbox. Canonicalising them for dedupe avoids paying twice.
DOT_INSENSITIVE_DOMAINS = {"gmail.com", "googlemail.com"}
GOOGLEMAIL_ALIAS = {"googlemail.com": "gmail.com"}

# Small built-in disposable list; extend with --disposable-file.
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "10minutemail.com",
    "tempmail.com", "temp-mail.org", "throwawaymail.com", "yopmail.com",
    "getnada.com", "trashmail.com", "sharklasers.com", "maildrop.cc",
    "dispostable.com", "fakeinbox.com", "mailnesia.com", "mintemail.com",
    "spamgourmet.com", "mailcatch.com", "tempinbox.com", "emailondeck.com",
    "moakt.com", "33mail.com", "tempr.email", "discard.email", "mohmal.com",
    "burnermail.io", "anonbox.net", "spam4.me", "grr.la", "guerrillamailblock.com",
}


# --------------------------------------------------------------------------- #
# Result model
# --------------------------------------------------------------------------- #

@dataclass
class Result:
    email: str                  # cleaned, lowercased address
    bucket: str = "clean"       # clean | rejected
    status: str = "ok"          # ok | bad_syntax | invalid_tld | disposable | duplicate
    is_role: bool = False
    is_disposable: bool = False
    canonical: str = ""         # dedupe key (gmail dots/+tags collapsed)

    def vr_fields(self) -> dict:
        return {
            "vr_email": self.email,
            "vr_bucket": self.bucket,
            "vr_status": self.status,
            "vr_role": "yes" if self.is_role else "",
            "vr_disposable": "yes" if self.is_disposable else "",
        }


# --------------------------------------------------------------------------- #
# Core offline logic
# --------------------------------------------------------------------------- #

def repair_email(email: str) -> str:
    """Salvage an address that has trailing text glued onto its TLD.

    Scrapers concatenate an email with whatever follows it when there's no
    separating whitespace in the HTML, e.g.
        "jainsalesagency.je@gmail.comwhatsapp" -> "jainsalesagency.je@gmail.com"
        "info@example.comHome"                 -> "info@example.com"
        "sales@shop.co.ukcall now"             -> "sales@shop.co.uk"
    Trailing digits/symbols are already stripped by extraction; this repairs
    glued *letters*. We cut at the real TLD — the LONGEST valid IANA TLD the
    final label starts with — so a genuine ".community" is never shortened to
    ".com". Returns the email unchanged if nothing recognisable can be cut.
    """
    if "@" not in email:
        return email
    local, _, domain = email.rpartition("@")
    if not local or "." not in domain:
        return email
    head, _, last = domain.rpartition(".")   # "gmail" , "comwhatsapp"
    if not head:
        return email
    low = last.lower()
    if low in VALID_TLDS:                     # final label already a real TLD
        return email
    # Longest valid TLD that `last` starts with (bias to keep the longer TLD).
    for i in range(len(low), 1, -1):
        if low[:i] in VALID_TLDS:
            return f"{local}@{head}.{last[:i]}"
    return email                              # no recognisable TLD to cut to


def extract_emails(cell: str) -> list[str]:
    """Pull and clean every email out of a messy cell, in order, deduped."""
    if not cell:
        return []
    out, seen = [], set()
    for e in EMAIL_FINDER.findall(cell):
        # Lowercase, drop stray dots, and strip a leading '+' artifact
        # ("+info@x" -> "info@x"). A '+' mid-local is a real tag, so only the
        # leading one is removed. Leading digits are kept (e.g. 3dshop7@...).
        e = e.strip(".").lower().lstrip("+")
        # Cut trailing junk glued onto the TLD ("...gmail.comwhatsapp").
        e = repair_email(e)
        if e and "@" in e and e not in seen:
            seen.add(e)
            out.append(e)
    return out


def canonicalize(email: str) -> str:
    """Dedupe key. Collapses Gmail dot/+tag aliases to one inbox."""
    try:
        local, domain = email.rsplit("@", 1)
    except ValueError:
        return email
    domain = GOOGLEMAIL_ALIAS.get(domain, domain)
    if domain in DOT_INSENSITIVE_DOMAINS:
        local = local.split("+", 1)[0].replace(".", "")
    else:
        local = local.split("+", 1)[0]
    return f"{local}@{domain}"


def check(email: str, disposable: set[str],
          reject_roles: set[str] | None = None) -> Result:
    """Offline-only classification of a single (already-cleaned) address.

    reject_roles: if given, addresses whose local-part is in this set are
    rejected (status 'role') so they are NOT sent to the paid tool. Pass None
    to keep the old behaviour (role addresses are only flagged, never rejected).
    """
    r = Result(email=email, canonical=canonicalize(email))

    if not SYNTAX_RE.match(email):
        r.bucket, r.status = "rejected", "bad_syntax"
        return r

    local, domain = email.rsplit("@", 1)
    tld = domain.rsplit(".", 1)[-1]
    if not TLD_RE.match(tld):
        r.bucket, r.status = "rejected", "invalid_tld"
        return r

    r.is_role = local in ROLE_LOCALS
    if domain in disposable:
        r.bucket, r.status, r.is_disposable = "rejected", "disposable", True
        return r

    if reject_roles and local in reject_roles:
        r.bucket, r.status, r.is_role = "rejected", "role", True
        return r

    r.bucket, r.status = "clean", "ok"
    return r


# --------------------------------------------------------------------------- #
# CSV helpers
# --------------------------------------------------------------------------- #

def pick_email_column(fieldnames: list[str]) -> str | None:
    for name in fieldnames:
        if name and name.strip().lower() in ("emails", "email", "e-mail", "mail"):
            return name
    return None


def _read_rows(path: str):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        return rows, (reader.fieldnames or [])


def _resolve_email_col(args, fieldnames) -> str:
    if not fieldnames:
        sys.exit("Input CSV has no header row.")
    col = args.email_column or pick_email_column(fieldnames)
    if not col or col not in fieldnames:
        sys.exit(f"Could not find an email column. Use --email-column. "
                 f"Available: {fieldnames}")
    return col


# --------------------------------------------------------------------------- #
# Mode A: annotate (all columns kept, vr_* appended)
# --------------------------------------------------------------------------- #

def process_csv(args, disposable: set[str], reject_roles: set[str] | None = None) -> None:
    rows, fieldnames = _read_rows(args.input)
    email_col = _resolve_email_col(args, fieldnames)
    print(f"Reading {len(rows)} rows; email column = '{email_col}'", file=sys.stderr)

    seen_canon: set[str] = set()
    counts = defaultdict(int)

    if args.explode:
        out_fields = list(fieldnames) + ["vr_email", "vr_bucket", "vr_status",
                                         "vr_role", "vr_disposable"]
    else:
        out_fields = list(fieldnames) + ["vr_clean", "vr_rejected", "vr_summary"]

    with open(args.output, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_fields, extrasaction="ignore")
        writer.writeheader()

        for row in rows:
            emails = extract_emails(row.get(email_col, ""))
            if args.explode:
                if not emails:
                    counts["no_email"] += 1
                    writer.writerow({**row, "vr_bucket": "no_email"})
                    continue
                for email in emails:
                    r = check(email, disposable, reject_roles)
                    if args.dedupe and r.bucket == "clean":
                        if r.canonical in seen_canon:
                            r.bucket, r.status = "rejected", "duplicate"
                        else:
                            seen_canon.add(r.canonical)
                    counts[r.status] += 1
                    counts[r.bucket] += 1
                    writer.writerow({**row, **r.vr_fields()})
            else:
                clean_list, rej_list, summary = [], [], []
                if not emails:
                    counts["no_email"] += 1
                for email in emails:
                    r = check(email, disposable, reject_roles)
                    if args.dedupe and r.bucket == "clean":
                        if r.canonical in seen_canon:
                            r.bucket, r.status = "rejected", "duplicate"
                        else:
                            seen_canon.add(r.canonical)
                    counts[r.status] += 1
                    counts[r.bucket] += 1
                    (clean_list if r.bucket == "clean" else rej_list).append(r.email)
                    summary.append(f"{r.email}={r.status}")
                writer.writerow({
                    **row,
                    "vr_clean": ";".join(clean_list),
                    "vr_rejected": ";".join(rej_list),
                    "vr_summary": " | ".join(summary),
                })

    _report(counts, args.output, split=False)


# --------------------------------------------------------------------------- #
# Mode B: split-buckets (separate clean / rejected files, chunked)
# --------------------------------------------------------------------------- #

def process_csv_split(args, disposable: set[str], reject_roles: set[str] | None = None) -> None:
    rows, fieldnames = _read_rows(args.input)
    email_col = _resolve_email_col(args, fieldnames)
    print(f"Reading {len(rows)} rows; email column = '{email_col}'", file=sys.stderr)

    stem = args.output[:-4] if args.output.lower().endswith(".csv") else args.output
    out_fields = list(fieldnames) + ["vr_status", "vr_role", "vr_disposable"]

    state = {b: {"idx": 1, "count": 0, "file": None, "writer": None}
             for b in ("clean", "rejected", "no_email")}

    def writer_for(bucket: str):
        st = state[bucket]
        if st["writer"] is None or st["count"] >= args.records_per_file:
            if st["file"] is not None:
                st["file"].close()
                st["idx"] += 1
                st["count"] = 0
            path = f"{stem}_{bucket}_{st['idx']}.csv"
            st["file"] = open(path, "w", newline="", encoding="utf-8")
            st["writer"] = csv.DictWriter(st["file"], fieldnames=out_fields,
                                          extrasaction="ignore")
            st["writer"].writeheader()
            print(f"  >> {path}", file=sys.stderr)
        return st

    seen_canon: set[str] = set()
    counts = defaultdict(int)

    for row in rows:
        emails = extract_emails(row.get(email_col, ""))
        if not emails:
            counts["no_email"] += 1
            st = writer_for("no_email")
            st["writer"].writerow({**row, "vr_status": "no_email",
                                   "vr_role": "", "vr_disposable": ""})
            st["count"] += 1
            continue
        for email in emails:
            r = check(email, disposable, reject_roles)
            if args.dedupe and r.bucket == "clean":
                if r.canonical in seen_canon:
                    r.bucket, r.status = "rejected", "duplicate"
                else:
                    seen_canon.add(r.canonical)
            counts[r.status] += 1
            counts[r.bucket] += 1
            st = writer_for(r.bucket)
            st["writer"].writerow({
                **row, email_col: r.email, "vr_status": r.status,
                "vr_role": "yes" if r.is_role else "",
                "vr_disposable": "yes" if r.is_disposable else "",
            })
            st["count"] += 1

    for st in state.values():
        if st["file"] is not None:
            st["file"].close()

    _report(counts, stem, split=True)


# --------------------------------------------------------------------------- #
# One-shot helper: filter ANY emails CSV into a single Reoon-ready file
# --------------------------------------------------------------------------- #

def filter_file(input_path, output_path, *, reject_roles=None, dedupe=True,
                log=None):
    """Read a CSV, keep only clean emails (valid syntax/TLD, not disposable,
    not a rejected role), optionally dedupe, and write ONE Reoon-ready file
    (one row per surviving email). Rejected/duplicate emails are counted, not
    written. Returns a counts dict."""
    rows, fieldnames = _read_rows(input_path)
    email_col = pick_email_column(fieldnames) or "emails"
    if email_col not in fieldnames:
        fieldnames = list(fieldnames) + [email_col]
    out_fields = list(fieldnames)
    for extra in ("vr_status", "vr_role", "vr_disposable"):
        if extra not in out_fields:
            out_fields.append(extra)

    disposable = set(DISPOSABLE_DOMAINS)
    seen = set()
    n_clean = n_filtered = n_no_email = 0
    reasons = defaultdict(int)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)

    with open(output_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=out_fields, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            emails = extract_emails(row.get(email_col, ""))
            if not emails:
                n_no_email += 1
                continue
            for em in emails:
                r = check(em, disposable, reject_roles)
                if dedupe and r.bucket == "clean":
                    if r.canonical in seen:
                        r.bucket, r.status = "rejected", "duplicate"
                    else:
                        seen.add(r.canonical)
                if r.bucket == "clean":
                    w.writerow({**row, email_col: r.email, "vr_status": r.status,
                                "vr_role": "yes" if r.is_role else "",
                                "vr_disposable": "yes" if r.is_disposable else ""})
                    n_clean += 1
                else:
                    n_filtered += 1
                    reasons[r.status] += 1

    if log:
        log(f"Filtered {os.path.basename(input_path)}: {n_clean} clean, "
            f"{n_filtered} filtered, {n_no_email} rows with no email.")
    return {"clean": n_clean, "filtered": n_filtered, "no_email": n_no_email,
            "reasons": dict(reasons), "output": output_path}


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

def _report(counts: dict, target: str, split: bool) -> None:
    clean = counts.get("clean", 0)
    rejected = counts.get("rejected", 0)
    total = clean + rejected
    print("\n=== Summary ===", file=sys.stderr)
    print(f"  total emails : {total}", file=sys.stderr)
    print(f"  CLEAN (send) : {clean}", file=sys.stderr)
    print(f"  REJECTED     : {rejected}", file=sys.stderr)
    for reason in ("bad_syntax", "invalid_tld", "disposable", "role", "duplicate"):
        if counts.get(reason):
            print(f"      - {reason:11}: {counts[reason]}", file=sys.stderr)
    if counts.get("no_email"):
        print(f"  NO-EMAIL rows: {counts['no_email']} (kept as leads)", file=sys.stderr)
    if total:
        pct = 100 * rejected / total
        print(f"\n  Credits saved: {rejected} of {total} "
              f"({pct:.1f}%) not sent to the paid tool.", file=sys.stderr)
    if split:
        print(f"\n  Send to paid tool -> {target}_clean_*.csv", file=sys.stderr)
        print(f"  Discard / review  -> {target}_rejected_*.csv", file=sys.stderr)
        if counts.get("no_email"):
            print(f"  No-email leads    -> {target}_no_email_*.csv", file=sys.stderr)
    else:
        print(f"\n  Wrote {target}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> None:
    p = argparse.ArgumentParser(
        description="Offline email pre-filter to save paid-verifier credits.")
    p.add_argument("--email", help="Check a single address and exit.")
    p.add_argument("-i", "--input", help="Input CSV path.")
    p.add_argument("-o", "--output", help="Output CSV path / stem.")
    p.add_argument("--email-column", help="Email column name (auto-detected).")
    p.add_argument("--explode", action="store_true",
                   help="One output row per email (annotate mode).")
    p.add_argument("--split-buckets", action="store_true",
                   help="Write separate <out>_clean_N.csv / <out>_rejected_N.csv "
                        "files, chunked, all original columns preserved.")
    p.add_argument("--records-per-file", type=int, default=25000,
                   help="Rows per file when --split-buckets (default 25000).")
    p.add_argument("--no-dedupe", dest="dedupe", action="store_false",
                   help="Keep duplicate addresses (default: dedupe to save credits).")
    p.add_argument("--disposable-file",
                   help="Extra disposable domains, one per line.")
    p.add_argument("--reject-roles", action="store_true",
                   help="Reject role addresses (noreply@, billing@, …) so they "
                        "are NOT sent to the paid tool. List = role_blocklist.txt "
                        "or built-in defaults.")
    p.add_argument("--roles-file",
                   help="Role local-parts to reject, one per line "
                        f"(default: {ROLE_BLOCKLIST_FILE}).")
    args = p.parse_args()

    disposable = set(DISPOSABLE_DOMAINS)
    if args.disposable_file and os.path.exists(args.disposable_file):
        with open(args.disposable_file, encoding="utf-8") as f:
            disposable.update(l.strip().lower() for l in f if l.strip())

    reject_roles = None
    if args.reject_roles:
        reject_roles = load_reject_roles(args.roles_file or ROLE_BLOCKLIST_FILE)
        print(f"Rejecting {len(reject_roles)} role local-parts.", file=sys.stderr)

    if args.email:
        emails = extract_emails(args.email) or [args.email.strip().lower()]
        for e in emails:
            print(json.dumps(asdict(check(e, disposable, reject_roles)), indent=2))
        return

    if not args.input or not args.output:
        p.error("Provide --email, or both -i/--input and -o/--output.")
    if args.split_buckets:
        process_csv_split(args, disposable, reject_roles)
    else:
        process_csv(args, disposable, reject_roles)


if __name__ == "__main__":
    main()
