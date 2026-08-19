#!/usr/bin/env python3
"""
Split processed leads into one file per category / industry.

Point it at a finished campaign folder (or any folder of CSVs, or one CSV) and
it writes one file per value of the category column:

    By_Category/
        Apparel.csv
        Home_and_Garden.csv
        Electronics.csv
        _Uncategorised.csv          rows with no category at all
        _Category_Summary.csv       how many rows each one got

The category column is found automatically — BuiltWith calls it `Vertical`,
Storeleads calls it `categories`, AI enrichment adds `ai_industry`. Name your
own with --column.

A cell holding several categories ("Apparel, Footwear") puts the row in EACH of
them by default, because that is usually what you want for targeting. Use
--first-only to file it under just the first one instead.

    python split_by_category.py "D:\\out\\Camp\\02_Active_Ready_For_Reoon"
    python split_by_category.py leads.csv --column ai_industry
    python split_by_category.py "D:\\out" --recursive --min-rows 50
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

# Where the category usually lives, best guess first. Matching ignores case,
# spaces and underscores.
CATEGORY_CANDIDATES = [
    "ai_industry", "vertical", "categories", "category", "industry",
    "company_vertical", "tags", "niche", "segment", "sector",
]

# What separates several categories inside one cell.
SPLIT_RE = re.compile(r"\s*[;,|/]\s*|\s{2,}")

UNCATEGORISED = "_Uncategorised"
SUMMARY_NAME = "_Category_Summary.csv"
OUT_DIR_NAME = "By_Category"


def _norm(name):
    return str(name).strip().lower().replace(" ", "").replace("_", "")


def find_category_column(fieldnames, preferred=None):
    """The category column in a header, or None."""
    lookup = {}
    for c in fieldnames or []:
        lookup.setdefault(_norm(c), c)
    if preferred:
        return lookup.get(_norm(preferred))
    for cand in CATEGORY_CANDIDATES:
        if _norm(cand) in lookup:
            return lookup[_norm(cand)]
    return None


def safe_name(value):
    """A category value turned into a usable file name."""
    name = re.sub(r"[^A-Za-z0-9]+", "_", str(value).strip()).strip("_")
    return (name[:70] or "Unnamed")


def categories_in(cell, first_only=False):
    """The categories in one cell. [] when there are none."""
    text = str(cell or "").strip()
    if not text or text.lower() in ("nan", "none", "-"):
        return []
    parts = [p.strip() for p in SPLIT_RE.split(text) if p.strip()]
    return parts[:1] if (first_only and parts) else parts


def find_csvs(target, recursive=False):
    if os.path.isfile(target):
        return [target]
    out = []
    if recursive:
        for root, dirs, names in os.walk(target):
            dirs[:] = [d for d in dirs if d != OUT_DIR_NAME]
            out += [os.path.join(root, n) for n in sorted(names)
                    if n.lower().endswith(".csv") and not n.startswith("_")]
    else:
        out = [os.path.join(target, n) for n in sorted(os.listdir(target))
               if n.lower().endswith(".csv") and not n.startswith("_")
               and os.path.isfile(os.path.join(target, n))]
    return out


def split(target, out_dir=None, column=None, first_only=False, min_rows=1,
          log=print):
    """Split every CSV under `target` by category. Returns a counts dict."""
    files = find_csvs(target, recursive=os.path.isdir(target))
    if not files:
        raise FileNotFoundError(f"No CSV files in {target}")

    base = target if os.path.isdir(target) else os.path.dirname(os.path.abspath(target))
    out_dir = out_dir or os.path.join(base, OUT_DIR_NAME)
    os.makedirs(out_dir, exist_ok=True)

    writers = {}          # category -> (file handle, DictWriter)
    counts = {}
    fieldnames = []
    rows_in = rows_out = 0
    col_used = column

    try:
        for path in files:
            with open(path, newline="", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                cat_col = find_category_column(reader.fieldnames, column)
                if not fieldnames:
                    fieldnames = list(reader.fieldnames or [])
                else:                       # union, so mixed files still work
                    for c in (reader.fieldnames or []):
                        if c not in fieldnames:
                            fieldnames.append(c)
                if cat_col is None:
                    log(f"  ! {os.path.basename(path)}: no category column "
                        f"(looked for {', '.join(CATEGORY_CANDIDATES[:4])}…) "
                        f"— skipped")
                    continue
                col_used = col_used or cat_col
                log(f"  {os.path.basename(path)}: category column '{cat_col}'")

                for row in reader:
                    rows_in += 1
                    cats = categories_in(row.get(cat_col), first_only) or [UNCATEGORISED]
                    for cat in cats:
                        key = safe_name(cat)
                        if key not in writers:
                            p = os.path.join(out_dir, f"{key}.csv")
                            fh = open(p, "w", newline="", encoding="utf-8")
                            w = csv.DictWriter(fh, fieldnames=fieldnames,
                                               extrasaction="ignore")
                            w.writeheader()
                            writers[key] = (fh, w)
                            counts[key] = 0
                        writers[key][1].writerow(row)
                        counts[key] += 1
                        rows_out += 1
    finally:
        for fh, _ in writers.values():
            fh.close()

    # Anything too small is folded away, so you are not left with 400 files
    # holding two rows each.
    dropped = 0
    if min_rows > 1:
        for key, n in sorted(counts.items()):
            if n < min_rows and key != UNCATEGORISED:
                try:
                    os.remove(os.path.join(out_dir, f"{key}.csv"))
                    dropped += 1
                    counts.pop(key)
                except OSError:
                    pass

    with open(os.path.join(out_dir, SUMMARY_NAME), "w", newline="",
              encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Category", "Rows", "File"])
        for key, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            w.writerow([key, n, f"{key}.csv"])

    log("")
    log(f"  category column : {col_used}")
    log(f"  rows read       : {rows_in:,}")
    log(f"  rows written    : {rows_out:,}"
        f"{'  (a row can be in several categories)' if not first_only else ''}")
    log(f"  categories      : {len(counts)}"
        f"{f' ({dropped} folded away, under --min-rows)' if dropped else ''}")
    log(f"  output          : {out_dir}")
    for key, n in sorted(counts.items(), key=lambda kv: -kv[1])[:15]:
        log(f"      {n:>8,}  {key}")
    return {"rows_in": rows_in, "rows_out": rows_out, "categories": counts,
            "out_dir": out_dir, "column": col_used}


def main() -> int:
    p = argparse.ArgumentParser(
        description="Split processed leads into one file per category/industry.")
    p.add_argument("target", help="A CSV, or a folder of CSVs (searched deeply).")
    p.add_argument("--outdir", help=f"Where to write (default: <target>/{OUT_DIR_NAME}).")
    p.add_argument("--column", help="Category column (default: auto-detect).")
    p.add_argument("--first-only", action="store_true",
                   help="A multi-category row goes in the FIRST one only "
                        "(default: in every one).")
    p.add_argument("--min-rows", type=int, default=1,
                   help="Drop categories with fewer rows than this.")
    args = p.parse_args()

    if not os.path.exists(args.target):
        sys.exit(f"Not found: {args.target}")
    split(args.target, args.outdir, args.column, args.first_only, args.min_rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
