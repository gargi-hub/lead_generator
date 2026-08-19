"""
The three pipeline steps, with no GUI attached.

verifier_gui.py drives these from its wizard; auto_pipeline.py drives the same
functions unattended over a whole folder. Keeping them here means there is ONE
implementation of what a campaign folder contains — the two run modes cannot
drift apart.

    step 1  clean_input()   expand emails, dedupe, drop gov/edu/mil, split
    step 2  websitechk.check_rows()   (used directly — nothing to wrap)
    step 3  sort_emails()   pre-filter and write the deliverable folders
"""

from __future__ import annotations

import csv
import os

import email_verifier
import pipeline_layout as layout
import websitechk


class RotatingCsvWriter:
    """Writes dict rows into <directory>/<prefix>_NNN.csv, rolling to a new file
    every `records_per_file` rows. Columns not in `fieldnames` are ignored."""

    def __init__(self, directory, prefix, fieldnames, records_per_file, log=print):
        self.directory = directory
        self.prefix = prefix
        self.fieldnames = fieldnames
        self.records_per_file = records_per_file
        self.log = log
        self.idx = 0
        self.count = 0
        self.total = 0
        self.file = None
        self.writer = None
        os.makedirs(directory, exist_ok=True)

    def _roll(self):
        if self.file is not None:
            self.file.close()
        self.idx += 1
        self.count = 0
        path = os.path.join(self.directory, f"{self.prefix}_{self.idx:03d}.csv")
        self.file = open(path, "w", newline="", encoding="utf-8")
        self.writer = csv.DictWriter(self.file, fieldnames=self.fieldnames,
                                     extrasaction="ignore")
        self.writer.writeheader()
        self.log(f"   + {path}")

    def write(self, row):
        if self.writer is None or self.count >= self.records_per_file:
            self._roll()
        self.writer.writerow(row)
        self.count += 1
        self.total += 1

    def close(self):
        if self.file is not None:
            self.file.close()
            self.file = None


# --------------------------------------------------------------------------- #
# STEP 1 — clean, classify, split
# --------------------------------------------------------------------------- #

def clean_input(input_path, run_dir, url_col=None, email_col=None, log=print):
    """Cleanup + domain rules + the with-email / no-email split.

    Writes everything into <run_dir>/01_Cleaned_Input and returns a dict:
        with_df, no_df, url_col, email_col, stats
    """
    clean_dir = os.path.join(run_dir, layout.DIR_CLEANED)
    os.makedirs(clean_dir, exist_ok=True)

    df, ucol, ecol = websitechk.expand_emails(input_path, url_col, email_col)
    stats = dict(websitechk.LAST_RUN_STATS)

    # Government / military / education / research come out here, before the
    # split, so they cannot reach ANY later file.
    df, excluded_df, review_df, dstats = websitechk.apply_domain_rules(
        df, ucol, ecol, log=log)
    stats.update(dstats)

    if len(excluded_df):
        p = os.path.join(clean_dir, layout.EXCLUDED_FILENAME)
        excluded_df.to_csv(p, index=False)
        log(f"   excluded -> {p}  ({len(excluded_df)} rows, never mailed)")
    if len(review_df):
        p = os.path.join(clean_dir, layout.REVIEW_FILENAME)
        review_df.to_csv(p, index=False)
        log(f"   review   -> {p}  ({len(review_df)} rows, kept in the campaign)")

    with_df, no_df = websitechk.split_by_email(df, ecol)
    with_path = os.path.join(clean_dir, layout.CLEANED_WITH_EMAIL_FILENAME)
    with_df.to_csv(with_path, index=False)
    log(f"   with email ({len(with_df)}) -> {with_path}")
    if len(no_df):
        no_path = os.path.join(clean_dir, layout.CLEANED_NO_EMAIL_FILENAME)
        no_df.to_csv(no_path, index=False)
        log(f"   no email   ({len(no_df)}) -> {no_path}")

    stats["with_email_rows"] = len(with_df)
    stats["no_email_rows"] = len(no_df)
    return {"with_df": with_df, "no_df": no_df, "url_col": ucol,
            "email_col": ecol, "stats": stats}


# --------------------------------------------------------------------------- #
# STEP 3 — offline pre-filter into the deliverable folders
# --------------------------------------------------------------------------- #

# Column names the pipeline adds. Every ready-for-Reoon file in the campaign
# gets these, in this order, after the data's own columns.
ADDED_COLUMNS = ["Status", "Status Code", "vr_status", "vr_role", "vr_disposable"]

SUF_READY = "ready"          # <set>_ready_NNN.csv
SUF_NOEMAIL = "no_email"     # <set>_no_email_NNN.csv


def ready_fields_for(rows):
    """The columns a deliverable file gets: website, email, whichever of
    KEEP_COLUMNS the data has, then the status columns."""
    if not rows:
        return list(ADDED_COLUMNS)
    return websitechk.keep_fields(list(rows[0].keys()) + ADDED_COLUMNS,
                                  extra=ADDED_COLUMNS)


def sort_emails(rows, email_col, ready_dir, noemail_dir, set_name, *,
                records_per_file=25000, noemail_per_file=25000, dedupe=True,
                reject_roles=None, keep_noemail=True, seen=None, log=print):
    """Pre-filter one set of rows (syntax / TLD / disposable / role / duplicate)
    and write the survivors to <ready_dir>/<set_name>_ready_NNN.csv.

    Rows with no address go to <noemail_dir> when keep_noemail (Active stores —
    the email extractor can still rescue those); for Inactive stores they are
    counted and dropped. Rejected addresses are COUNTED, never written: the
    whole point is to not pay Reoon for them.

    `seen` — pass a shared set to dedupe ACROSS calls (e.g. across every file
    of an unattended folder run). Returns a counts dict.
    """
    disposable = set(email_verifier.DISPOSABLE_DOMAINS)
    if seen is None:
        seen = set()
    clean_n = rej_n = noemail_n = noemail_dropped = 0
    reasons = {"bad_syntax": 0, "invalid_tld": 0, "disposable": 0,
               "role": 0, "duplicate": 0}

    out_fields = ready_fields_for(rows)
    log(f"   columns kept ({len(out_fields)}): {', '.join(out_fields)}")
    rw = RotatingCsvWriter(ready_dir, f"{set_name}_{SUF_READY}", out_fields,
                           records_per_file, log)
    nw = (RotatingCsvWriter(noemail_dir, f"{set_name}_{SUF_NOEMAIL}", out_fields,
                            noemail_per_file, log) if keep_noemail else None)
    try:
        for row in rows:
            emails = email_verifier.extract_emails(row.get(email_col, ""))
            if not emails:
                if keep_noemail:
                    nw.write({**row, "vr_status": "no_email",
                              "vr_role": "", "vr_disposable": ""})
                    noemail_n += 1
                else:
                    noemail_dropped += 1
                continue
            for em in emails:
                res = email_verifier.check(em, disposable, reject_roles)
                if dedupe and res.bucket == "clean":
                    if res.canonical in seen:
                        res.bucket, res.status = "rejected", "duplicate"
                    else:
                        seen.add(res.canonical)
                if res.bucket == "clean":
                    rw.write({**row, email_col: res.email,
                              "vr_status": res.status,
                              "vr_role": "yes" if res.is_role else "",
                              "vr_disposable": "yes" if res.is_disposable else ""})
                    clean_n += 1
                else:
                    rej_n += 1              # counted only, not written
                    if res.status in reasons:
                        reasons[res.status] += 1
    finally:
        rw.close()
        if nw:
            nw.close()

    emailed = clean_n + rej_n
    return {"ready": clean_n, "filtered": rej_n, "no_email_kept": noemail_n,
            "no_email_dropped": noemail_dropped, "reasons": reasons,
            "credits_saved_pct": (100 * rej_n / emailed) if emailed else 0.0,
            "ready_files": rw.idx, "no_email_files": nw.idx if nw else 0}
