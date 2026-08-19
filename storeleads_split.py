"""
Split a large Storeleads CSV export into Indian Shopify and Squarespace stores.

The export is far too big to load into memory (6 GB+), so this streams the file
row by row and writes matches out as it goes. Every column from the source is
preserved -- the header is copied verbatim and rows are written unchanged.

Typical use:

    # 1. Look at what is actually in the file first (reads only the first rows)
    python storeleads_split.py "D:\\data\\storeleads.csv" --inspect

    # 2. Run the real extraction
    python storeleads_split.py "D:\\data\\storeleads.csv"

Outputs, written next to the input file unless --outdir is given:

    Shopify_India.csv
    Squarespace_India.csv

If the auto-detected columns are wrong, override them:

    python storeleads_split.py file.csv --country-col country --platform-col platform
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import os
import sys
import time
from collections import Counter

# Storeleads rows can carry very long fields (tech lists, descriptions), which
# blow past csv's default 128 KB field cap.
csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

# Column names we will look for, best guess first. Matching is case-insensitive
# and ignores spaces/underscores, so "Country Code" and "country_code" both hit.
COUNTRY_COL_CANDIDATES = [
    "country_code",
    "countrycode",
    "country",
    "merchant_country",
    "store_country",
    "location_country",
    "geo_country",
    "billing_country",
    "hq_country",
]

PLATFORM_COL_CANDIDATES = [
    "platform",
    "platform_name",
    "ecommerce_platform",
    "cms",
    "technology",
    "platform_type",
]

# Values that mean India in the country column.
INDIA_VALUES = {"in", "ind", "india", "republic of india"}

TARGETS = {
    "shopify": "Shopify_India.csv",
    "squarespace": "Squarespace_India.csv",
}


def normalize(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


def open_text(path: str):
    """Open plain or gzipped CSV as UTF-8 text, tolerating stray bad bytes."""
    if path.lower().endswith((".gz", ".gzip")):
        raw = gzip.open(path, "rb")
    else:
        raw = open(path, "rb")
    # newline="" is required by the csv module so quoted newlines survive.
    return io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")


def pick_column(header: list[str], candidates: list[str], override: str | None, kind: str) -> int:
    if override:
        for i, col in enumerate(header):
            if normalize(col) == normalize(override):
                return i
        sys.exit(f"ERROR: --{kind}-col '{override}' not found. Columns: {', '.join(header)}")

    norm = {normalize(c): i for i, c in enumerate(header)}
    for cand in candidates:
        if normalize(cand) in norm:
            return norm[normalize(cand)]

    sys.exit(
        f"ERROR: could not find a {kind} column automatically.\n"
        f"Columns in file: {', '.join(header)}\n"
        f"Re-run with --{kind}-col <name>."
    )


def sniff_delimiter(path: str) -> str:
    """Detect just the delimiter. We deliberately do not reuse the sniffed
    dialect wholesale -- Sniffer often reports quoting=QUOTE_NONE, which makes
    the writer fail on any field containing a comma."""
    with open_text(path) as fh:
        sample = fh.read(256 * 1024)
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def make_reader(fh, delimiter: str):
    return csv.reader(fh, delimiter=delimiter, quotechar='"', doublequote=True)


def make_writer(fh, delimiter: str):
    return csv.writer(
        fh,
        delimiter=delimiter,
        quotechar='"',
        doublequote=True,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="\n",
    )


def inspect(path: str, rows: int, country_override, platform_override) -> None:
    delimiter = sniff_delimiter(path)
    with open_text(path) as fh:
        reader = make_reader(fh, delimiter)
        header = next(reader)

        print(f"File      : {path}")
        print(f"Size      : {os.path.getsize(path) / 1024**3:.2f} GB")
        print(f"Delimiter : {delimiter!r}")
        print(f"Columns   : {len(header)}\n")
        for i, col in enumerate(header):
            print(f"  [{i:>3}] {col}")

        c_idx = pick_column(header, COUNTRY_COL_CANDIDATES, country_override, "country")
        p_idx = pick_column(header, PLATFORM_COL_CANDIDATES, platform_override, "platform")
        print(f"\nDetected country column : [{c_idx}] {header[c_idx]}")
        print(f"Detected platform column: [{p_idx}] {header[p_idx]}")

        countries: Counter = Counter()
        platforms: Counter = Counter()
        india_platforms: Counter = Counter()
        n = 0
        for row in reader:
            if len(row) <= max(c_idx, p_idx):
                continue
            countries[row[c_idx].strip()] += 1
            platforms[row[p_idx].strip()] += 1
            if row[c_idx].strip().lower() in INDIA_VALUES:
                india_platforms[row[p_idx].strip()] += 1
            n += 1
            if n >= rows:
                break

        print(f"\n--- sampled {n:,} rows ---")
        print("\nTop country values:")
        for val, cnt in countries.most_common(15):
            flag = "  <-- treated as India" if val.lower() in INDIA_VALUES else ""
            print(f"  {cnt:>8,}  {val!r}{flag}")
        print("\nTop platform values:")
        for val, cnt in platforms.most_common(15):
            print(f"  {cnt:>8,}  {val!r}")
        if india_platforms:
            print("\nPlatforms seen on Indian rows in this sample:")
            for val, cnt in india_platforms.most_common(15):
                print(f"  {cnt:>8,}  {val!r}")
        else:
            print("\nNo Indian rows in this sample -- normal if the file is sorted by country.")
        print("\nIf the detected columns look right, re-run without --inspect.")


def split(path: str, outdir: str, country_override, platform_override) -> None:
    delimiter = sniff_delimiter(path)
    total_bytes = os.path.getsize(path)
    os.makedirs(outdir, exist_ok=True)

    handles: dict[str, tuple] = {}
    counts: Counter = Counter()
    other_india: Counter = Counter()
    scanned = 0
    short_rows = 0
    start = time.time()

    with open_text(path) as fh:
        reader = make_reader(fh, delimiter)
        header = next(reader)

        c_idx = pick_column(header, COUNTRY_COL_CANDIDATES, country_override, "country")
        p_idx = pick_column(header, PLATFORM_COL_CANDIDATES, platform_override, "platform")
        print(f"Country column : [{c_idx}] {header[c_idx]}")
        print(f"Platform column: [{p_idx}] {header[p_idx]}")
        print(f"Output folder  : {outdir}\n")

        try:
            for key, filename in TARGETS.items():
                out_path = os.path.join(outdir, filename)
                f = open(out_path, "w", encoding="utf-8", newline="")
                w = make_writer(f, delimiter)
                w.writerow(header)  # all fields, verbatim
                handles[key] = (f, w, out_path)

            for row in reader:
                scanned += 1

                if scanned % 250_000 == 0:
                    done = fh.buffer.tell() if hasattr(fh, "buffer") else 0
                    pct = (done / total_bytes * 100) if total_bytes else 0
                    rate = scanned / max(time.time() - start, 0.001)
                    print(
                        f"  {scanned:>12,} rows | {pct:5.1f}% | {rate:,.0f} rows/s | "
                        + " ".join(f"{k}={counts[k]:,}" for k in TARGETS),
                        flush=True,
                    )

                if len(row) <= max(c_idx, p_idx):
                    short_rows += 1
                    continue

                if row[c_idx].strip().lower() not in INDIA_VALUES:
                    continue

                platform = row[p_idx].strip().lower()
                for key in TARGETS:
                    if key in platform:
                        handles[key][1].writerow(row)
                        counts[key] += 1
                        break
                else:
                    other_india[row[p_idx].strip()] += 1
        finally:
            for f, _, _ in handles.values():
                f.close()

    elapsed = time.time() - start
    print(f"\nDone in {elapsed/60:.1f} min. Scanned {scanned:,} rows.")
    for key in TARGETS:
        _, _, out_path = handles[key]
        size = os.path.getsize(out_path) / 1024**2
        print(f"  {counts[key]:>10,} rows -> {out_path}  ({size:,.1f} MB)")

    if short_rows:
        print(f"\n  {short_rows:,} malformed/short rows skipped.")
    if other_india:
        total_other = sum(other_india.values())
        print(f"\n  {total_other:,} Indian stores were NOT written (platform is neither):")
        for val, cnt in other_india.most_common(10):
            print(f"    {cnt:>10,}  {val!r}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv_path", help="Path to the Storeleads CSV (.csv or .csv.gz)")
    ap.add_argument("--outdir", help="Output folder (default: same folder as the input file)")
    ap.add_argument("--country-col", help="Override the country column name")
    ap.add_argument("--platform-col", help="Override the platform column name")
    ap.add_argument("--inspect", action="store_true", help="Show columns and sample values, then exit")
    ap.add_argument("--sample", type=int, default=200_000, help="Rows to sample with --inspect")
    args = ap.parse_args()

    if not os.path.isfile(args.csv_path):
        sys.exit(f"ERROR: file not found: {args.csv_path}")

    if args.inspect:
        inspect(args.csv_path, args.sample, args.country_col, args.platform_col)
        return

    outdir = args.outdir or os.path.dirname(os.path.abspath(args.csv_path))
    split(args.csv_path, outdir, args.country_col, args.platform_col)


if __name__ == "__main__":
    main()
