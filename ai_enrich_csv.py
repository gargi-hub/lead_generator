#!/usr/bin/env python3
"""
AI enrichment — CSV adapter (also the easiest way to VALIDATE quality today).

Reads a final Reoon CSV, adds the ai_* personalization columns, writes a new CSV.
Resumable: rows already enriched (ai_status == "ok") in the output are kept and
not re-billed. Use --mock to dry-run the whole pipeline with no API key.

  # try 20 rows for free (no API key needed) to see the columns/shape
  python ai_enrich_csv.py in.csv out.csv --mock --limit 20

  # real run (needs OPENAI_API_KEY)
  set OPENAI_API_KEY=sk-...
  python ai_enrich_csv.py in.csv out.csv --workers 8
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ai_enrich_core as core


def _read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        r = csv.DictReader(f)
        return list(r), list(r.fieldnames or [])


def _key(row, fieldnames):
    for name in ("domain", "website", "url", "domain_url"):
        for fn in fieldnames:
            if fn.lower() == name:
                return str(row.get(fn, "")).strip().lower()
    return ""


def run(input_path, output_path, *, model, workers, limit, mock, log=print,
        progress_cb=None):
    rows, fieldnames = _read_csv(input_path)
    if limit:
        rows = rows[:limit]
    out_fields = list(fieldnames) + [c for c in core.AI_COLUMNS
                                     if c not in fieldnames]

    # resume: reuse already-enriched rows from an existing output. A row is
    # "done" when it already has a finished campaign email (the deliverable).
    done = {}
    if os.path.exists(output_path):
        prev, _ = _read_csv(output_path)
        for r in prev:
            if str(r.get("ai_campaign_email", "")).strip():
                done[_key(r, out_fields)] = {c: r.get(c, "") for c in core.AI_COLUMNS}

    todo = [(i, r) for i, r in enumerate(rows)
            if _key(r, fieldnames) not in done]
    log(f"{len(rows)} rows; {len(rows) - len(todo)} already done, "
        f"{len(todo)} to enrich.")
    if not mock and todo:
        log(f"Est. cost (~{model}): ${core.estimate_cost(len(todo), model)} "
            f"for {len(todo)} records.")

    client = core.make_client(model=model, mock=mock)
    results = {}
    if todo:
        n = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(core.enrich_one, r, client): i for i, r in todo}
            for fut in as_completed(futs):
                i = futs[fut]
                results[i] = fut.result()
                n += 1
                if progress_cb:
                    progress_cb(n, len(todo))
                if n % 25 == 0 or n == len(todo):
                    log(f"  enriched {n}/{len(todo)}")

    n_ok = n_err = 0
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=out_fields, extrasaction="ignore")
        w.writeheader()
        for i, row in enumerate(rows):
            k = _key(row, fieldnames)
            enr = results.get(i) or done.get(k) or {}
            if str(enr.get("ai_campaign_email", "")).strip():
                n_ok += 1
            elif enr:
                n_err += 1                 # attempted but produced no email
            w.writerow({**row, **enr})
    log(f"Wrote {output_path}: {n_ok} enriched ok, {n_err} error/skip.")
    return {"total": len(rows), "ok": n_ok, "errors": n_err, "output": output_path}


def main():
    p = argparse.ArgumentParser(description="AI-enrich a Reoon CSV.")
    p.add_argument("input")
    p.add_argument("output")
    p.add_argument("--model", default=core.env_model())
    p.add_argument("--workers", type=int, default=core.env_workers())
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--mock", action="store_true",
                   help="Use the offline mock model (no API key / no cost).")
    args = p.parse_args()
    run(args.input, args.output, model=args.model, workers=args.workers,
        limit=args.limit or None, mock=args.mock)


if __name__ == "__main__":
    main()
