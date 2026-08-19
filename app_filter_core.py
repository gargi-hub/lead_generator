#!/usr/bin/env python3
"""
App-store record filter — CORE engine.

Walks a folder (and every subfolder), scans every CSV **and Excel** file, and
keeps only the rows that have a mobile app: i.e. `android_app_id` OR `ios_app_id`
is non-empty (one or both). Matching rows are streamed into ONE new CSV that
keeps ALL original columns (the union across every scanned file/sheet, so
nothing is lost).

Built for BIG data:
  * Streams row-by-row — a 100+ MB CSV never loads into RAM; Excel is read with
    openpyxl's read_only mode so huge sheets stay memory-light too.
  * Header-only first pass to learn the columns (reads one line / one row per
    file), then a streaming second pass for the data.
  * Scans CSV, XLSX and XLSM. Every worksheet in a workbook is scanned, not just
    the first — so multi-sheet exports are fully covered.
  * Per-file/per-sheet try/except so one corrupt file can't kill the whole run.
  * Auto-detects the CSV delimiter (, ; tab |) per file, tolerates messy
    encoding, and handles rows with too few / too many fields without dropping
    them (short rows pad with blanks, long rows keep the extra cells ignored).

I/O-agnostic: a Tkinter GUI (app_filter_gui.py) and a CLI both drive this.
"""

from __future__ import annotations

import csv
import os
import re
import sys

# Some store exports have very large cells (JSON blobs, long descriptions). Lift
# the csv field cap so those rows don't raise "field larger than field limit".
try:
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
except OverflowError:                       # 32-bit builds
    csv.field_size_limit(2**31 - 1)

DEFAULT_ANDROID_FIELD = "android_app_id"
DEFAULT_IOS_FIELD = "ios_app_id"
SOURCE_COLUMN = "source_file"

# For the "final list" output: which source columns hold the website and the
# email, in priority order (first one present in a file wins). The exports in
# the wild use several different names for each.
WEBSITE_CANDIDATES = ["website", "domain", "domain_url", "url", "site"]
EMAIL_CANDIDATES = ["emails", "email"]

# Fixed columns of the final unique list.
FINAL_FIELDS = ["website", DEFAULT_ANDROID_FIELD, DEFAULT_IOS_FIELD, "email"]

# Split an emails cell into separate addresses. These exports use several
# separators — commas, semicolons, and (in the StoreLeads data) colons — plus
# pipes/slashes/whitespace. Emails never contain any of these, so it's safe.
_EMAIL_SPLIT = re.compile(r"[,;:/|\s]+")

# File extensions we know how to read.
CSV_EXTS = (".csv",)
EXCEL_EXTS = (".xlsx", ".xlsm")

# Values that look present but mean "empty".
_EMPTY_TOKENS = {"", "nan", "none", "null", "n/a", "na", "-"}

_DELIMS = [",", ";", "\t", "|"]


# --------------------------------------------------------------------------- #
#  File discovery
# --------------------------------------------------------------------------- #
def find_data_files(folder: str):
    """Yield every readable CSV/Excel path under `folder`, recursively.

    Skips Excel temp-lock files (``~$...``) and anything that isn't a CSV or a
    supported Excel workbook. Case-insensitive on the extension.
    """
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if name.startswith("~$"):           # open-in-Excel lock file
                continue
            low = name.lower()
            if low.endswith(CSV_EXTS) or low.endswith(EXCEL_EXTS):
                yield os.path.join(root, name)


# Kept for backward compatibility (older callers/imports).
def find_csv_files(folder: str):
    """Deprecated alias — now yields CSV *and* Excel files."""
    return find_data_files(folder)


def _kind(path: str) -> str:
    low = path.lower()
    if low.endswith(EXCEL_EXTS):
        return "excel"
    return "csv"


# --------------------------------------------------------------------------- #
#  Small helpers
# --------------------------------------------------------------------------- #
def _open(path: str):
    """Open a text file for csv reading, tolerant of BOM and odd bytes."""
    return open(path, newline="", encoding="utf-8-sig", errors="replace")


def sniff_delimiter(sample_line: str) -> str:
    """Pick the most likely delimiter from a header line (default comma)."""
    best, best_n = ",", -1
    for d in _DELIMS:
        n = sample_line.count(d)
        if n > best_n:
            best, best_n = d, n
    return best if best_n > 0 else ","


def _find_field(header, wanted: str) -> str | None:
    """Case-insensitive match of a wanted column name against a header list."""
    wl = wanted.strip().lower()
    for h in header:
        if str(h).strip().lower() == wl:
            return h
    return None


def is_empty(value) -> bool:
    return str(value).strip().lower() in _EMPTY_TOKENS


def row_has_app(row: dict, andr_key, ios_key) -> bool:
    """True if the row has an Android app id OR an iOS app id (one or both)."""
    a = row.get(andr_key, "") if andr_key else ""
    i = row.get(ios_key, "") if ios_key else ""
    return (not is_empty(a)) or (not is_empty(i))


def _norm_header(raw) -> list[str]:
    """Normalise a raw header row into stable, non-empty column names.

    Blank / None headers get a positional placeholder (``column_3``) so their
    data isn't silently merged into one nameless bucket.
    """
    header = []
    for i, h in enumerate(raw):
        name = "" if h is None else str(h).strip()
        header.append(name or f"column_{i + 1}")
    return header


# --------------------------------------------------------------------------- #
#  Source enumeration: each CSV = 1 source; each Excel worksheet = 1 source
# --------------------------------------------------------------------------- #
def _excel_available() -> bool:
    try:
        import openpyxl  # noqa: F401
        return True
    except Exception:
        return False


def _csv_sources(path: str):
    """Yield one source dict for a CSV file, or nothing if unreadable/empty."""
    try:
        with _open(path) as f:
            first = f.readline()
            if not first:
                return
            delim = sniff_delimiter(first)
            raw = next(csv.reader([first], delimiter=delim), [])
    except Exception:
        return
    header = _norm_header(raw)
    if not header:
        return
    yield {"path": path, "kind": "csv", "label": None,
           "delim": delim, "sheet": None, "header": header}


def _excel_sources(path: str):
    """Yield one source dict per worksheet that has a header row."""
    import openpyxl
    wb = None
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        for sheet in wb.sheetnames:
            ws = wb[sheet]
            raw = None
            for raw in ws.iter_rows(values_only=True):     # first non-None row
                break
            if raw is None:
                continue
            header = _norm_header(raw)
            if not header:
                continue
            label = f"{sheet}" if len(wb.sheetnames) > 1 else None
            yield {"path": path, "kind": "excel", "label": label,
                   "delim": None, "sheet": sheet, "header": header}
    finally:
        if wb is not None:
            try:
                wb.close()
            except Exception:
                pass


def iter_sources(path: str):
    """Yield every scannable table (source) inside a file."""
    if _kind(path) == "excel":
        yield from _excel_sources(path)
    else:
        yield from _csv_sources(path)


# --------------------------------------------------------------------------- #
#  Row streaming
# --------------------------------------------------------------------------- #
def _row_from_values(header, ncols, raw):
    """Zip a raw value sequence onto the normalised header.

    Tolerates ragged rows: short rows pad with "", long rows drop the extra
    trailing cells (there's no named column to hold them).
    """
    vals = list(raw)
    if len(vals) < ncols:
        vals += [""] * (ncols - len(vals))
    return {key: ("" if val is None else str(val))
            for key, val in zip(header, vals)}


def _iter_csv_rows(src):
    """Stream dict rows from a CSV source, tolerant of ragged field counts.

    Uses csv.reader (not DictReader) so we can align every row onto our
    normalised header — including blank/placeholder column names from pass 1.
    """
    header = src["header"]
    ncols = len(header)
    with _open(src["path"]) as f:
        reader = csv.reader(f, delimiter=src["delim"])
        for i, raw in enumerate(reader):
            if i == 0:
                continue                        # skip header row
            if not raw:
                continue                        # blank line
            yield _row_from_values(header, ncols, raw)


def _iter_excel_rows(src):
    """Stream dict rows from one Excel worksheet, tolerant of ragged rows."""
    import openpyxl
    wb = openpyxl.load_workbook(src["path"], read_only=True, data_only=True)
    try:
        ws = wb[src["sheet"]]
        header = src["header"]
        ncols = len(header)
        for i, raw in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                continue                        # skip header row
            yield _row_from_values(header, ncols, raw)
    finally:
        try:
            wb.close()
        except Exception:
            pass


def _iter_rows(src):
    if src["kind"] == "excel":
        yield from _iter_excel_rows(src)
    else:
        yield from _iter_csv_rows(src)


def _src_name(src, folder) -> str:
    """Human label for a source: relative path, plus sheet name for Excel."""
    rel = os.path.relpath(src["path"], folder)
    if src.get("label"):
        return f"{rel} [{src['label']}]"
    return rel


# --------------------------------------------------------------------------- #
#  Main scan
# --------------------------------------------------------------------------- #
def scan_folder(folder: str, output_path: str, *,
                android_field: str = DEFAULT_ANDROID_FIELD,
                ios_field: str = DEFAULT_IOS_FIELD,
                add_source_column: bool = True,
                log=print, progress_cb=None, should_cancel=None) -> dict:
    """Scan every CSV/Excel under `folder`, write app-having rows to `output_path`.

    Returns a stats dict. `progress_cb(sources_done, sources_total, matched, current)`
    is called as work proceeds; `should_cancel()` (if given) aborts cleanly.
    """
    def cancelled():
        return bool(should_cancel and should_cancel())

    files = sorted(find_data_files(folder))
    total_files = len(files)
    n_csv = sum(1 for p in files if _kind(p) == "csv")
    n_xls = total_files - n_csv
    log(f"Found {total_files} data file(s) under:\n  {folder}\n"
        f"  ({n_csv} CSV, {n_xls} Excel)")

    if n_xls and not _excel_available():
        log("  ⚠ openpyxl is not installed — Excel files will be SKIPPED.\n"
            "    Install it with:  pip install openpyxl")

    if not total_files:
        return _stats(0, 0, 0, 0, 0, output_path, False)

    # ---- Pass 1: learn the columns (union) + which sources are scannable ---- #
    union: list[str] = []
    seen = set()
    plan = []                      # list of source dicts (+ andr_key/ios_key)
    files_skipped = 0
    for path in files:
        if cancelled():
            return _stats(total_files, 0, files_skipped, 0, 0, output_path, True)
        rel = os.path.relpath(path, folder)
        try:
            srcs = list(iter_sources(path))
        except Exception as e:
            files_skipped += 1
            log(f"  skip (unreadable): {rel}  ({type(e).__name__}: {e})")
            continue
        if not srcs:
            files_skipped += 1
            log(f"  skip (empty/no header): {rel}")
            continue

        kept_any = False
        for src in srcs:
            andr_key = _find_field(src["header"], android_field)
            ios_key = _find_field(src["header"], ios_field)
            if not andr_key and not ios_key:
                continue
            src["andr_key"], src["ios_key"] = andr_key, ios_key
            for col in src["header"]:
                if col not in seen:
                    seen.add(col)
                    union.append(col)
            plan.append(src)
            kept_any = True
        if not kept_any:
            files_skipped += 1
            log(f"  skip (no {android_field}/{ios_field} column): {rel}")

    if not plan:
        log(f"No file had an '{android_field}' or '{ios_field}' column — nothing to do.")
        return _stats(total_files, 0, files_skipped, 0, 0, output_path, False)

    out_fields = list(union)
    if add_source_column and SOURCE_COLUMN not in out_fields:
        out_fields.append(SOURCE_COLUMN)

    log(f"{len(plan)} table(s) have app columns; {len(out_fields)} total columns. "
        f"Scanning rows…")

    # ---- Pass 2: stream rows, keep the ones with an app -------------------- #
    rows_total = rows_matched = 0
    sources_scanned = 0
    n_plan = len(plan)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)

    with open(output_path, "w", newline="", encoding="utf-8-sig") as out_f:
        writer = csv.DictWriter(out_f, fieldnames=out_fields, extrasaction="ignore")
        writer.writeheader()

        for idx, src in enumerate(plan, start=1):
            if cancelled():
                log("Cancelled.")
                return _stats(total_files, sources_scanned, files_skipped,
                              rows_total, rows_matched, output_path, True)
            name = _src_name(src, folder)
            file_matched = 0
            try:
                for row in _iter_rows(src):
                    rows_total += 1
                    if row_has_app(row, src["andr_key"], src["ios_key"]):
                        if add_source_column:
                            row[SOURCE_COLUMN] = name
                        writer.writerow(row)
                        rows_matched += 1
                        file_matched += 1
                    if progress_cb and rows_total % 50_000 == 0:
                        progress_cb(idx - 1, n_plan, rows_matched, name)
            except Exception as e:                       # keep going on bad files
                files_skipped += 1
                log(f"  ERROR reading {name}: {type(e).__name__}: {e}")
                continue
            sources_scanned += 1
            log(f"  [{idx}/{n_plan}] {name}: {file_matched} with app")
            if progress_cb:
                progress_cb(idx, n_plan, rows_matched, name)

    log(f"\nDone. Scanned {rows_total:,} rows in {sources_scanned} table(s); "
        f"{rows_matched:,} had an Android or iOS app.\nWrote: {output_path}")
    return _stats(total_files, sources_scanned, files_skipped, rows_total,
                  rows_matched, output_path, False)


def _stats(files_total, files_scanned, files_skipped, rows_total, rows_matched,
           output, cancelled):
    return {"files_total": files_total, "files_scanned": files_scanned,
            "files_skipped": files_skipped, "rows_total": rows_total,
            "rows_matched": rows_matched, "output": output, "cancelled": cancelled}


# --------------------------------------------------------------------------- #
#  Final unique list:  website + android/ios id + email, one row per email
# --------------------------------------------------------------------------- #
def split_emails(raw) -> list[str]:
    """Split an emails cell into individual, plausibly-valid addresses.

    Handles multi-email cells separated by commas/semicolons/spaces and strips
    stray wrapping punctuation. Keeps only tokens that look like an address
    (something@something.tld).
    """
    out = []
    seen_local = set()
    for tok in _EMAIL_SPLIT.split(str(raw or "")):
        tok = tok.strip().strip("<>\"'()[]").strip(".")
        if "@" not in tok:
            continue
        local, _, dom = tok.partition("@")
        if not local or "." not in dom:
            continue
        low = tok.lower()
        if low not in seen_local:            # de-dupe within the one cell
            seen_local.add(low)
            out.append(tok)
    return out


def _first_field(header, candidates):
    """First candidate column name that exists in this header (else None)."""
    for cand in candidates:
        key = _find_field(header, cand)
        if key:
            return key
    return None


def scan_folder_final(folder: str, output_path: str, *,
                      android_field: str = DEFAULT_ANDROID_FIELD,
                      ios_field: str = DEFAULT_IOS_FIELD,
                      website_fields=None, email_fields=None,
                      log=print, progress_cb=None, should_cancel=None) -> dict:
    """Scan every CSV/Excel under `folder` and write the FINAL unique list.

    Output columns: website, android_app_id, ios_app_id, email.
    A row is kept only if it has (an Android OR iOS app id) AND at least one
    email. Multi-email cells are exploded to one row per email, and the whole
    output is de-duplicated by email address (first occurrence wins).
    """
    website_fields = website_fields or WEBSITE_CANDIDATES
    email_fields = email_fields or EMAIL_CANDIDATES

    def cancelled():
        return bool(should_cancel and should_cancel())

    files = sorted(find_data_files(folder))
    total_files = len(files)
    n_csv = sum(1 for p in files if _kind(p) == "csv")
    n_xls = total_files - n_csv
    log(f"Found {total_files} data file(s) under:\n  {folder}\n"
        f"  ({n_csv} CSV, {n_xls} Excel)")

    if n_xls and not _excel_available():
        log("  ⚠ openpyxl is not installed — Excel files will be SKIPPED.\n"
            "    Install it with:  pip install openpyxl")
    if not total_files:
        return _stats(0, 0, 0, 0, 0, output_path, False)

    # ---- Pass 1: find sources that have an app col, a website col AND email -- #
    plan = []
    files_skipped = 0
    for path in files:
        if cancelled():
            return _stats(total_files, 0, files_skipped, 0, 0, output_path, True)
        rel = os.path.relpath(path, folder)
        try:
            srcs = list(iter_sources(path))
        except Exception as e:
            files_skipped += 1
            log(f"  skip (unreadable): {rel}  ({type(e).__name__}: {e})")
            continue
        if not srcs:
            files_skipped += 1
            log(f"  skip (empty/no header): {rel}")
            continue

        kept_any = False
        for src in srcs:
            header = src["header"]
            andr_key = _find_field(header, android_field)
            ios_key = _find_field(header, ios_field)
            email_key = _first_field(header, email_fields)
            web_key = _first_field(header, website_fields)
            if not andr_key and not ios_key:
                continue
            if not email_key:
                continue
            src.update(andr_key=andr_key, ios_key=ios_key,
                       email_key=email_key, web_key=web_key)
            plan.append(src)
            kept_any = True
        if not kept_any:
            files_skipped += 1
            log(f"  skip (needs an app id column AND an email column): {rel}")

    if not plan:
        log("No file had both an app-id column and an email column — nothing to do.")
        return _stats(total_files, 0, files_skipped, 0, 0, output_path, False)

    log(f"{len(plan)} table(s) qualify. Extracting unique (website, app id, email)…")

    # ---- Pass 2: stream, explode emails, keep first sighting of each email -- #
    seen_emails: set[str] = set()
    rows_total = rows_written = 0
    dup_skipped = no_email = 0
    sources_scanned = 0
    n_plan = len(plan)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)

    with open(output_path, "w", newline="", encoding="utf-8-sig") as out_f:
        writer = csv.DictWriter(out_f, fieldnames=FINAL_FIELDS, extrasaction="ignore")
        writer.writeheader()

        for idx, src in enumerate(plan, start=1):
            if cancelled():
                log("Cancelled.")
                return _stats(total_files, sources_scanned, files_skipped,
                              rows_total, rows_written, output_path, True)
            name = _src_name(src, folder)
            file_written = 0
            try:
                for row in _iter_rows(src):
                    rows_total += 1
                    if not row_has_app(row, src["andr_key"], src["ios_key"]):
                        continue
                    emails = split_emails(row.get(src["email_key"], ""))
                    if not emails:
                        no_email += 1
                        continue
                    website = (row.get(src["web_key"], "").strip()
                               if src["web_key"] else "")
                    android = row.get(src["andr_key"], "").strip() if src["andr_key"] else ""
                    ios = row.get(src["ios_key"], "").strip() if src["ios_key"] else ""
                    for em in emails:
                        key = em.lower()
                        if key in seen_emails:
                            dup_skipped += 1
                            continue
                        seen_emails.add(key)
                        writer.writerow({"website": website,
                                         DEFAULT_ANDROID_FIELD: android,
                                         DEFAULT_IOS_FIELD: ios,
                                         "email": em})
                        rows_written += 1
                        file_written += 1
                    if progress_cb and rows_total % 50_000 == 0:
                        progress_cb(idx - 1, n_plan, rows_written, name)
            except Exception as e:
                files_skipped += 1
                log(f"  ERROR reading {name}: {type(e).__name__}: {e}")
                continue
            sources_scanned += 1
            log(f"  [{idx}/{n_plan}] {name}: +{file_written} unique email(s)")
            if progress_cb:
                progress_cb(idx, n_plan, rows_written, name)

    log(f"\nDone. Scanned {rows_total:,} rows in {sources_scanned} table(s).\n"
        f"  {rows_written:,} unique emails written "
        f"({dup_skipped:,} duplicate emails skipped, "
        f"{no_email:,} app rows had no email).\nWrote: {output_path}")
    return _stats(total_files, sources_scanned, files_skipped, rows_total,
                  rows_written, output_path, False)


def main():
    import argparse
    p = argparse.ArgumentParser(
        description="Scan all CSV and Excel files under a folder and keep rows "
                    "that have an Android or iOS app id.")
    p.add_argument("folder", help="Folder to scan (searched recursively).")
    p.add_argument("output", help="Output CSV path for the matching rows.")
    p.add_argument("--android-field", default=DEFAULT_ANDROID_FIELD)
    p.add_argument("--ios-field", default=DEFAULT_IOS_FIELD)
    p.add_argument("--no-source-column", action="store_true",
                   help="Do not add a 'source_file' column to the output.")
    p.add_argument("--final", action="store_true",
                   help="Write the FINAL unique list instead of all columns: "
                        "website, android_app_id, ios_app_id, email — one row "
                        "per unique email, requiring both an app id and an email.")
    args = p.parse_args()
    if args.final:
        scan_folder_final(args.folder, args.output,
                          android_field=args.android_field, ios_field=args.ios_field)
    else:
        scan_folder(args.folder, args.output,
                    android_field=args.android_field, ios_field=args.ios_field,
                    add_source_column=not args.no_source_column)


if __name__ == "__main__":
    main()
