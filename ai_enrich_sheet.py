#!/usr/bin/env python3
"""
AI enrichment — Google Sheets adapter (writes the ai_* columns straight into
your final Reoon Google Sheet, no upload/download).

Setup (one-time — see AI_ENRICHMENT_README.md for screenshots-level detail):
  1. Create a Google Cloud service account, enable the Google Sheets API, and
     download its JSON key.
  2. Share your Google Sheet with the service account's email (Editor).
  3. set OPENAI_API_KEY=sk-...

Run:
  python ai_enrich_sheet.py --sheet-url "<url>" --service-account creds.json
  # options: --worksheet "Sheet1"  --workers 8  --limit 50  --model gpt-4o-mini

Resumable: a row that already has an ai_campaign_email is skipped (never
re-billed). Writes are batched and retried on rate limits, safe on large sheets.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ai_enrich_core as core

FLUSH_EVERY_ROWS = 40      # write results back to the sheet every N enriched rows
_MAX_WRITE_RETRIES = 5


def _open_ws(sheet_url, worksheet, service_account_file):
    import gspread
    if not os.path.isfile(service_account_file):
        raise FileNotFoundError(f"Service-account JSON not found: {service_account_file}")
    gc = gspread.service_account(filename=service_account_file)
    sh = gc.open_by_url(sheet_url)
    ws = sh.worksheet(worksheet) if worksheet else sh.sheet1
    return gc, ws


def _ensure_ai_headers(ws, header):
    """Append any missing ai_* columns to row 1; return {col_name: col_index}."""
    header = list(header)
    missing = [c for c in core.AI_COLUMNS if c not in header]
    start = len(header) + 1
    for offset, name in enumerate(missing):
        ws.update_cell(1, start + offset, name)
        header.append(name)
    return {name: header.index(name) + 1 for name in core.AI_COLUMNS}


def _flush(ws, cells, log):
    if not cells:
        return
    for attempt in range(_MAX_WRITE_RETRIES):
        try:
            ws.update_cells(cells)
            return
        except Exception as e:
            wait = 2 * (attempt + 1)
            log(f"  (write retry {attempt + 1}: {type(e).__name__}; sleeping {wait}s)")
            time.sleep(wait)
    log("  WARNING: a batch of writes failed after retries (will retry next run).")


def run(sheet_url, *, worksheet=None, service_account_file="creds.json",
        model=core.DEFAULT_MODEL, workers=8, limit=None, mock=False, log=print,
        progress_cb=None):
    import gspread  # noqa: F401  (import early so a missing dep fails clearly)

    _gc, ws = _open_ws(sheet_url, worksheet, service_account_file)
    header = ws.row_values(1)
    if not header:
        raise RuntimeError("The worksheet has no header row.")
    col_index = _ensure_ai_headers(ws, header)

    records = ws.get_all_records()   # list of dicts keyed by header
    # resume: a row is done once it already has a finished campaign email.
    todo = [(i, r) for i, r in enumerate(records)
            if not str(r.get("ai_campaign_email", "")).strip()]
    if limit:
        todo = todo[:limit]
    log(f"{len(records)} rows in sheet; {len(todo)} to enrich"
        f"{' (limited)' if limit else ''}.")
    if not mock and todo:
        log(f"Est. cost (~{model}): ${core.estimate_cost(len(todo), model)}.")
    if not todo:
        return {"total": len(records), "enriched": 0}

    client = core.make_client(model=model, mock=mock)
    import gspread
    Cell = gspread.cell.Cell

    buffer, done = [], 0
    enriched = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(core.enrich_one, r, client): i for i, r in todo}
        rows_since_flush = 0
        for fut in as_completed(futs):
            i = futs[fut]
            enr = fut.result()
            sheet_row = i + 2                       # +1 header, +1 to 1-index
            for name in core.AI_COLUMNS:
                buffer.append(Cell(sheet_row, col_index[name], str(enr.get(name, ""))))
            enriched += 1
            done += 1
            rows_since_flush += 1
            if progress_cb:
                progress_cb(done, len(todo))
            if rows_since_flush >= FLUSH_EVERY_ROWS or done == len(todo):
                _flush(ws, buffer, log)
                buffer = []
                rows_since_flush = 0
                log(f"  wrote {done}/{len(todo)} back to the sheet")
    log(f"Done — enriched {enriched} rows into the sheet.")
    return {"total": len(records), "enriched": enriched}


def main():
    p = argparse.ArgumentParser(description="AI-enrich a Google Sheet in place.")
    p.add_argument("--sheet-url", "-s", required=True)
    p.add_argument("--worksheet", "-w", default=None,
                   help="Worksheet/tab name (default: first tab).")
    p.add_argument("--service-account", "-c", default=core.env_service_account(),
                   help="Path to the service-account JSON key "
                        "(default: GOOGLE_SERVICE_ACCOUNT_FILE or creds.json).")
    p.add_argument("--model", default=core.env_model())
    p.add_argument("--workers", type=int, default=core.env_workers())
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--mock", action="store_true",
                   help="Offline mock model (no API key / no cost) — for a test tab.")
    args = p.parse_args()
    run(args.sheet_url, worksheet=args.worksheet,
        service_account_file=args.service_account, model=args.model,
        workers=args.workers, limit=args.limit or None, mock=args.mock)


if __name__ == "__main__":
    main()
