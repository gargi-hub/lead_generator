#!/usr/bin/env python3
"""
Unattended mode — point it at a folder and walk away.

It finds every CSV in the folder (subfolders included), and for each one runs
the WHOLE pipeline with no buttons to press:

    1. clean      expand multi-email cells, dedupe, drop government / military
                  / education / research records
    2. check      is the website alive? (one network call per unique domain,
                  answered from the shared cache when it was seen before)
    3. sort       offline email pre-filter -> 02 / 03 / 04
    4. queue      hand the Active stores that had NO email to the extraction
                  queue — and move straight on to the next file

Each input file gets its own campaign folder under the output root, so the
layout is exactly what the wizard produces — just made for you, file by file.

EXTRACTION IS NOT PART OF THIS RUN ANY MORE
  It used to be: step 4 crawled every no-email store before the next file was
  touched. Steps 1-3 are cheap — mostly cached lookups — but crawling downloads
  real pages from tens of thousands of real sites, so bolting them together
  turned a one-hour folder into a two- or three-DAY one, with the Reoon-ready
  files finished on day one and unusable behind the crawl. Worse, a crawl being
  told "429 Too Many Requests" needs to back off for a while, and inside the
  pipeline backing off meant stopping everything.

  So step 4 now takes milliseconds: it writes the campaign onto the extraction
  queue and moves on. `extract_queue.py` drains that queue in its own process,
  at its own pace, and its results still land in the campaign's
  02_Active_Ready_For_Reoon — the layout is unchanged, only the timing is.

      python extract_queue.py list            what is waiting
      python extract_queue.py run --detach    start crawling, in the background

  `--extract` puts the old inline crawl back for one run, if you ever want it.

BUILT TO BE LEFT ALONE
  * Resumable. Progress is written to `_auto_state.json` after every file. If
    the machine is shut down, killed or crashes, re-running continues at the
    next unfinished file; nothing is redone.
  * Restart-proof. `--install-autostart` puts a shortcut in your Startup folder
    that resumes every unfinished run at logon. (Nothing can run while the PC
    is off — it continues the moment you are back.)
  * Paced. A rest between files (default 4 minutes) keeps the machine usable
    and stops the network stack from being hammered for hours on end.

    python auto_pipeline.py "D:\\leads"                    # start / resume
    python auto_pipeline.py "D:\\leads" --outdir "D:\\out"
    python auto_pipeline.py --resume-all                   # everything unfinished
    python auto_pipeline.py --install-autostart            # …at every logon
    python auto_pipeline.py --status                       # what is going on
    python auto_pipeline.py --stop "D:\\leads"             # stop after this file
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import autostart
import email_extract_core as extract_core
import email_verifier
import extract_queue
import pipeline_layout as layout
import pipeline_steps as steps
import websitechk
from domain_cache import DomainCache

_HERE = os.path.dirname(os.path.abspath(__file__))

# Every unattended run registers here so --resume-all can find it after a
# reboot. Overridable for tests, and inherited by the processes we spawn.
RUNS_FILE = os.environ.get("AUTO_RUNS_FILE",
                           os.path.join(_HERE, ".auto_runs.json"))

# ONE unattended run per machine. Six of them once ran at once, across two
# folders, all contending for the single domain cache — that is what caused
# the "database is locked" failures. Files are processed one at a time
# within a run, and now runs are one at a time too.
GLOBAL_LOCK = os.path.join(_HERE, ".auto_pipeline.lock")

STATE_NAME = "_auto_state.json"     # inside the output root
STOP_NAME = "_auto_STOP"            # create it to stop after the current file
LOG_NAME = "_auto_log.txt"          # human-readable trace of the whole run
AUTOSTART_TASK = "LeadPipeline_AutoResume"    # Startup folder — fires at logon
WATCHDOG_TASK = "LeadPipeline_Watchdog"       # scheduled task — fires on a timer

# How often the run stamps "I am still here" into the state file while it is
# busy inside one long step. Anything fresher than STALE_AFTER is alive.
HEARTBEAT_SECONDS = 10
STALE_AFTER = 120

DEFAULT_REST_MINUTES = 4.0          # breather between files
DEFAULT_WORKERS = 20


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _write_json(path, data):
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def state_path(output_root):
    return os.path.join(output_root, STATE_NAME)


def stop_path(output_root):
    return os.path.join(output_root, STOP_NAME)


def log_path(output_root):
    return os.path.join(output_root, LOG_NAME)


def read_state(output_root):
    return _read_json(state_path(output_root))


def make_logger(output_root):
    """print() to the console AND append to _auto_log.txt.

    The log file is the point: a background run is started with pythonw and
    detached, so its console output goes nowhere. Without a file on disk there
    would be no way to see what it has been doing.
    """
    path = log_path(output_root)
    os.makedirs(output_root, exist_ok=True)

    def log(message=""):
        line = str(message)
        try:
            print(line)
        except Exception:
            pass                       # no console at all (pythonw)
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
    return log


def is_running(state) -> tuple:
    """(alive, why) for a run's state dict.

    THE PROCESS ID IS THE AUTHORITY. A live pid means the run is alive, full
    stop — a quiet heartbeat only ever changes the wording, never the verdict.
    That matters for two reasons:

      * A single step can legitimately run for hours without a beat (checking
        200k domains, crawling a huge no-email set). Calling that "dead" would
        be wrong.
      * unfinished_runs() skips whatever is alive. If a busy run were reported
        dead, --resume-all — or the watchdog, every 15 minutes — would launch a
        SECOND process onto the same campaign folders.

    So: dead only when the pid is gone, or the run finished on purpose.
    """
    if not state:
        return False, "no run recorded here"
    label = state.get("state", "unknown")
    if label in ("done", "stopped"):
        return False, label
    pid = state.get("pid")
    if not autostart.pid_alive(pid):
        return False, f"process {pid} is gone — interrupted"

    age = time.time() - float(state.get("updated_at") or 0)
    if age > STALE_AFTER:
        return True, (f"{label} (pid {pid} alive) — but no progress reported "
                      f"for {age / 60:.0f} min, so it is deep inside one long "
                      f"step. Check the log for what it last did.")
    return True, f"{label}, heartbeat {age:.0f}s ago"


def acquire_global_lock(folder, log=print, force=False) -> bool:
    """Claim the single run slot. False if another run already holds it.

    The holder's pid is checked, so a lock left behind by a crash never blocks
    anything — it is simply taken over."""
    held = _read_json(GLOBAL_LOCK)
    if held and autostart.pid_alive(held.get("pid")) and held.get("pid") != os.getpid():
        if not force:
            log(f"{_now()}  ANOTHER RUN IS ACTIVE - pid {held.get('pid')} is "
                f"processing {held.get('folder')}")
            log("  Only one unattended run is allowed at a time, so the runs do "
                "not fight over the shared domain cache.")
            log("  Wait for it, stop it with --stop, or pass --force.")
            return False
        log(f"{_now()}  --force: taking the run slot from pid {held.get('pid')}")
    _write_json(GLOBAL_LOCK, {"pid": os.getpid(), "folder": folder,
                              "started": time.time()})
    return True


def release_global_lock():
    """Only ever release our own claim — never another run's."""
    held = _read_json(GLOBAL_LOCK)
    if held and held.get("pid") == os.getpid():
        try:
            os.remove(GLOBAL_LOCK)
        except OSError:
            pass


def find_csvs(folder):
    """Every CSV under `folder`, subfolders included, EXCLUDING anything the
    pipeline itself produces — otherwise a second run would try to process its
    own campaign folders."""
    skip_dirs = {layout.DIR_CLEANED, layout.DIR_ACTIVE_READY,
                 layout.DIR_INACTIVE_READY, layout.DIR_NO_EMAIL}
    extracted_base = os.path.splitext(layout.EXTRACTED_READY_FILENAME)[0].lower()
    out = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in skip_dirs and
                   not d.startswith(".")]
        for name in sorted(names):
            low = name.lower()
            if not low.endswith(".csv"):
                continue
            if low.startswith(extracted_base) or low.startswith("00_summary"):
                continue
            if low.startswith("01_cleaned") or low.startswith("01_excluded") \
                    or low.startswith("01_review"):
                continue
            out.append(os.path.join(root, name))
    return sorted(out)


def campaign_name_for(input_path, folder):
    """A campaign folder name that stays unique for nested inputs:
    'in/india/shopify.csv' -> 'india__shopify'."""
    rel = os.path.relpath(input_path, folder)
    rel = os.path.splitext(rel)[0]
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in (".", "")]
    name = "__".join(parts)
    return "".join(c if (c.isalnum() or c in "-_ .") else "_" for c in name)[:120]


# --------------------------------------------------------------------------- #
# The run registry (for --resume-all after a reboot)
# --------------------------------------------------------------------------- #

def load_runs():
    runs = _read_json(RUNS_FILE, [])
    return runs if isinstance(runs, list) else []


def save_runs(runs):
    _write_json(RUNS_FILE, runs)


def register_run(folder, output_root, cmd):
    key = os.path.abspath(output_root)
    runs = [r for r in load_runs() if r.get("output_root") != key]
    runs.append({"folder": os.path.abspath(folder), "output_root": key,
                 "cmd": list(cmd), "registered": time.time()})
    save_runs(runs)


def unfinished_runs():
    """Runs that were interrupted and can be picked up again.

    A run whose process is STILL ALIVE is deliberately not in this list. Without
    that check, resuming (by hand, at logon, or from the watchdog) would start a
    second copy of a run that is already going — two processes writing the same
    campaign folders, each unaware of the other.
    """
    out = []
    for run in load_runs():
        st = read_state(run.get("output_root", "")) or {}
        if st.get("state") in ("done", "stopped"):
            continue
        if not os.path.isdir(str(run.get("folder") or "")):
            continue
        alive, _why = is_running(st)
        if alive:
            continue                    # already going — leave it alone
        out.append(run)
    return out


def resume_all(log=print):
    """Relaunch every unfinished run, detached. Returns how many started."""
    runs = unfinished_runs()
    if not runs:
        log(f"{_now()}  nothing unfinished.")
        return 0
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
    started = 0
    for run in runs:
        try:
            # A stale STOP file would make the resumed run quit immediately.
            try:
                os.remove(stop_path(run["output_root"]))
            except OSError:
                pass
            subprocess.Popen(run["cmd"], cwd=_HERE, close_fds=True,
                             creationflags=flags)
            started += 1
            log(f"{_now()}  resumed: {run['folder']}")
        except Exception as e:
            log(f"{_now()}  could not resume {run.get('folder')}: {e}")
    return started


# --------------------------------------------------------------------------- #
# One input file, all the way through
# --------------------------------------------------------------------------- #

def process_file(input_path, run_dir, opts, cache, seen_emails, log=print,
                 should_stop=None, beat=None):
    """Run every step for ONE csv. Returns a stats dict.

    `beat(text)` — optional; called while long steps run so the state file
    keeps showing a fresh heartbeat and you can tell it has not died."""
    beat = beat or (lambda _text="": None)
    os.makedirs(run_dir, exist_ok=True)
    t0 = time.time()

    # ---- step 1: clean, classify, split ---------------------------------- #
    beat("cleaning")
    log(f"{_now()}  [1/4] cleaning {os.path.basename(input_path)}")
    cleaned = steps.clean_input(input_path, run_dir, log=log)
    stats = dict(cleaned["stats"])
    ecol = cleaned["email_col"]
    ucol = cleaned["url_col"]

    # The no-email rows go through too (see --skip-no-email): they are the ones
    # step 4 can rescue, and an unattended run is meant to produce addresses.
    work_df = cleaned["with_df"]
    if opts.get("include_no_email", True) and len(cleaned["no_df"]):
        import pandas as pd
        work_df = pd.concat([work_df, cleaned["no_df"]], ignore_index=True)

    rows = work_df.to_dict("records")
    if not rows:
        log("        nothing with an email address — file done.")
        stats.update({"active": 0, "inactive": 0, "ready": 0,
                      "seconds": round(time.time() - t0, 1)})
        return stats

    # ---- step 2: which websites are alive -------------------------------- #
    # The slowest step by far, so it beats as it goes: without that the status
    # would look frozen for an hour on a big file.
    log(f"{_now()}  [2/4] checking {len(rows)} rows")
    beat(f"checking websites (0/{len(rows)} rows)")
    active, inactive, wstats = websitechk.check_rows(
        rows, ucol, workers=opts.get("workers", DEFAULT_WORKERS), cache=cache,
        max_age_days=opts.get("recheck_days", 0), log=log,
        progress=lambda d, t: beat(f"checking websites ({d}/{t} domains)"),
        should_stop=should_stop)
    stats.update({f"web_{k}": v for k, v in wstats.items()})
    log(f"        active={len(active)}  inactive={len(inactive)}  "
        f"(cache hits {wstats.get('cache_hits', 0)})")

    # ---- step 3: sort the emails into the deliverable folders ------------ #
    beat("sorting emails")
    log(f"{_now()}  [3/4] sorting emails")
    reject_roles = (email_verifier.load_reject_roles()
                    if opts.get("reject_roles", True) else None)
    ready_dirs = {"active": os.path.join(run_dir, layout.DIR_ACTIVE_READY),
                  "inactive": os.path.join(run_dir, layout.DIR_INACTIVE_READY)}
    noemail_dir = os.path.join(run_dir, layout.DIR_NO_EMAIL)

    totals = {}
    for set_name, set_rows in (("active", active), ("inactive", inactive)):
        if not set_rows:
            continue
        totals[set_name] = steps.sort_emails(
            set_rows, ecol, ready_dirs[set_name], noemail_dir, set_name,
            records_per_file=opts.get("records_per_file", 25000),
            noemail_per_file=opts.get("noemail_per_file", 25000),
            dedupe=opts.get("dedupe", True), reject_roles=reject_roles,
            keep_noemail=(set_name == "active"),   # only Active are rescuable
            seen=seen_emails, log=log)
        t = totals[set_name]
        log(f"        {set_name}: ready={t['ready']} filtered={t['filtered']} "
            f"no_email={t['no_email_kept']}")

    stats["ready_active"] = totals.get("active", {}).get("ready", 0)
    stats["ready_inactive"] = totals.get("inactive", {}).get("ready", 0)
    stats["no_email_kept"] = totals.get("active", {}).get("no_email_kept", 0)
    stats["filtered"] = sum(t["filtered"] for t in totals.values())
    stats["active"] = len(active)
    stats["inactive"] = len(inactive)

    # ---- step 4: hand the Active stores with no email to the queue ------- #
    # Queueing, not crawling. See the note at the top of this file: this is the
    # step that used to take days, and it now takes a few milliseconds.
    stats["extracted"] = 0
    stats["queued_for_extraction"] = 0
    if stats["no_email_kept"]:
        if opts.get("extract_emails"):
            # Opt-in only (--extract), for when you deliberately want the crawl
            # to happen inside this run.
            beat(f"crawling {stats['no_email_kept']} sites for emails")
            log(f"{_now()}  [4/4] crawling {stats['no_email_kept']} sites with "
                f"no email (--extract)")
            stats["extracted"] = _extract_missing(run_dir, noemail_dir, opts, log,
                                                  should_stop, beat)
        elif opts.get("queue_extraction", True):
            log(f"{_now()}  [4/4] queueing {stats['no_email_kept']} sites with "
                f"no email for the extractor")
            stats["queued_for_extraction"] = _queue_extraction(
                run_dir, noemail_dir, input_path, stats["no_email_kept"], log)

    stats["seconds"] = round(time.time() - t0, 1)
    _write_campaign_summary(run_dir, input_path, stats)
    return stats


def _queue_extraction(run_dir, noemail_dir, input_path, sites, log):
    """Put this campaign's no-email stores on the extraction queue.

    Nothing is crawled here — that is the entire point. Returns the number of
    sites handed over (0 if there was nothing, or the queue could not be
    written, which must never take the pipeline down with it).
    """
    try:
        entry = extract_queue.enqueue(
            run_dir, input_dir=noemail_dir, sites=sites,
            source=input_path, log=log)
    except Exception as e:
        log(f"        could not queue for extraction: {type(e).__name__}: {e}")
        log(f"        (the files are still in {layout.DIR_NO_EMAIL} — queue them "
            f"later with:  python extract_queue.py add \"{run_dir}\")")
        return 0
    if entry is None:
        return 0
    return sites


def _extract_missing(run_dir, noemail_dir, opts, log, should_stop, beat=None):
    """Crawl the 04 files and write the addresses found into 02. Returns the
    number of ready rows added."""
    beat = beat or (lambda _t="": None)
    if not extract_core.email_scraper.available():
        log("        (crawler not installed — skipping extraction)")
        return 0
    files = extract_core.find_input_csvs(noemail_dir)
    if not files:
        return 0
    out_dir = os.path.join(run_dir, layout.DIR_ACTIVE_READY)

    def on_progress(status):
        d, t = status.get("done", 0), status.get("total", 0)
        beat(f"crawling for emails ({d}/{t} sites, {status.get('found', 0)} found)")

    try:
        summary = extract_core.run_extraction_files(
            files, out_dir,
            # NOT the pipeline's worker count. The website check asks one cheap
            # question per domain; a crawl downloads real pages, and twenty of
            # those at once from one IP is what earned us "Too Many Requests".
            workers=opts.get("extract_workers", extract_core.DEFAULT_WORKERS),
            pages=opts.get("pages", 3), only_missing=True, prefilter=True,
            reject_roles=(email_verifier.load_reject_roles()
                          if opts.get("reject_roles", True) else None),
            dedupe=opts.get("dedupe", True), should_stop=should_stop,
            progress_cb=on_progress, log=log)
    except Exception as e:
        log(f"        extraction failed: {type(e).__name__}: {e}")
        return 0
    return sum(p.get("emails", 0) for p in summary.get("per_file", []))


def _write_campaign_summary(run_dir, input_path, stats):
    rows = [("Metric", "Value"), ("Input file", input_path),
            ("Processed at", _now()), ("", "")]
    labels = [
        ("original_rows", "Original input rows"),
        ("final_rows", "Rows after cleaning"),
        ("removed_duplicates", "Duplicates removed"),
        ("excluded_government", "Government excluded"),
        ("excluded_education", "Education excluded"),
        ("excluded_military", "Military excluded"),
        ("excluded_research", "Research excluded"),
        ("excluded_institutional", "Institutional excluded"),
        ("excluded_invalid_domain", "Invalid/missing domain"),
        ("review", "Flagged for review (kept)"),
        ("with_email_rows", "Rows with an email"),
        ("no_email_rows", "Rows without an email"),
        ("active", "Active stores"),
        ("inactive", "Inactive stores"),
        ("ready_active", "READY for Reoon (active)"),
        ("ready_inactive", "READY for Reoon (inactive)"),
        ("filtered", "Filtered out (credits saved)"),
        ("no_email_kept", "Active stores with no email"),
        ("queued_for_extraction", "Queued for email extraction"),
        ("extracted", "Emails found by crawling"),
        ("seconds", "Seconds taken"),
    ]
    for key, label in labels:
        if key in stats:
            rows.append((label, stats[key]))
    try:
        with open(os.path.join(run_dir, layout.SUMMARY_FILENAME), "w",
                  newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# The folder run
# --------------------------------------------------------------------------- #

def run_folder(folder, output_root=None, opts=None, log=None):
    """Process every CSV in `folder`, resuming whatever a previous run left."""
    opts = dict(opts or {})
    folder = os.path.abspath(folder)
    output_root = os.path.abspath(output_root or os.path.join(folder, "Processed"))
    os.makedirs(output_root, exist_ok=True)
    log = log or make_logger(output_root)

    # Refuse to start on top of a live run. Four processes ended up sharing
    # one output root, all writing the same campaign folders and fighting over
    # the domain cache — that contention is what produced 27 "database is
    # locked" failures. One run per output folder, always.
    previous = read_state(output_root) or {}
    alive, why = is_running(previous)
    if alive and previous.get("pid") != os.getpid() and not opts.get("force"):
        log(f"{_now()}  ALREADY RUNNING for this folder - {why}")
        log(f"  pid {previous.get('pid')} owns {output_root}")
        log("  Not starting a second copy. Stop that one first, or pass "
            "--force if you are certain it is gone.")
        return previous

    if not acquire_global_lock(folder, log=log, force=opts.get("force")):
        return previous

    files = find_csvs(folder)
    state = read_state(output_root) or {}
    done = {f["input"]: f for f in state.get("files", []) if f.get("state") == "done"}

    entries = []
    for path in files:
        prev = done.get(path)
        entries.append(prev or {"input": path, "state": "pending",
                                "campaign": campaign_name_for(path, folder)})

    state = {"folder": folder, "output_root": output_root, "state": "running",
             "started_at": state.get("started_at") or time.time(),
             "updated_at": time.time(), "pid": os.getpid(),
             "files_total": len(entries),
             "files_done": sum(1 for e in entries if e["state"] == "done"),
             "current": "", "options": opts, "files": entries}
    _write_json(state_path(output_root), state)

    log("=" * 70)
    log(f"{_now()}  UNATTENDED RUN")
    log(f"  folder : {folder}")
    log(f"  output : {output_root}")
    log(f"  files  : {len(entries)} ({state['files_done']} already done)")
    log(f"  rest   : {opts.get('rest_minutes', DEFAULT_REST_MINUTES)} min "
        f"between files")
    log("=" * 70)

    def stopping():
        return os.path.exists(stop_path(output_root))

    def beat(text=""):
        """Stamp 'still alive, doing this' into the state file. Throttled to
        one write per HEARTBEAT_SECONDS so a tight loop cannot thrash the disk
        — but a change of activity is always written straight away."""
        now = time.time()
        changed = bool(text) and text != state.get("activity")
        if not changed and now - float(state.get("updated_at") or 0) < HEARTBEAT_SECONDS:
            return
        if text:
            state["activity"] = text
        state["updated_at"] = now
        _write_json(state_path(output_root), state)

    cache = None if opts.get("no_cache") else DomainCache()
    # ONE dedupe set for the whole folder: the same address turning up in two
    # different files is still a duplicate, and still costs a Reoon credit.
    seen_emails = set()
    rest_minutes = float(opts.get("rest_minutes", DEFAULT_REST_MINUTES))
    stopped = False

    try:
        for i, entry in enumerate(entries, 1):
            if entry["state"] == "done":
                continue
            if stopping():
                stopped = True
                log(f"{_now()}  STOP requested — stopping cleanly.")
                break

            run_dir = os.path.join(output_root, entry["campaign"])
            state["current"] = entry["input"]
            state["updated_at"] = time.time()
            _write_json(state_path(output_root), state)

            log("")
            log("-" * 70)
            log(f"{_now()}  FILE {i}/{len(entries)}: {entry['input']}")
            entry["started_at"] = time.time()
            try:
                entry["stats"] = process_file(entry["input"], run_dir, opts,
                                              cache, seen_emails, log=log,
                                              should_stop=stopping, beat=beat)
                entry["state"] = "stopped" if stopping() else "done"
            except Exception:
                entry["state"] = "error"
                entry["error"] = traceback.format_exc().splitlines()[-1]
                log(f"{_now()}  ERROR on {entry['input']}: {entry['error']}")

            entry["finished_at"] = time.time()
            state["files_done"] = sum(1 for e in entries if e["state"] == "done")
            state["updated_at"] = time.time()
            _write_json(state_path(output_root), state)

            # ---- breather ------------------------------------------------ #
            more_to_do = any(e["state"] == "pending" for e in entries)
            if more_to_do and rest_minutes > 0 and not stopping():
                log(f"{_now()}  resting {rest_minutes:g} min "
                    f"(keeps the machine usable; it carries on by itself)")
                state["state"] = "resting"
                state["resume_at"] = time.time() + rest_minutes * 60
                _write_json(state_path(output_root), state)
                # Keep beating through the rest, or a 4-minute pause would look
                # exactly like a hang to anyone checking on it.
                _rest(rest_minutes * 60, stopping, beat)
                state["state"] = "running"
                state.pop("resume_at", None)
    finally:
        if cache is not None:
            cache.close()
        release_global_lock()

    left = sum(1 for e in entries if e["state"] == "pending")
    state["state"] = "stopped" if (stopped or left) else "done"
    state["current"] = ""
    state["updated_at"] = time.time()
    _write_json(state_path(output_root), state)

    log("")
    log("=" * 70)
    log(f"{_now()}  {'STOPPED' if state['state'] == 'stopped' else 'ALL DONE'}"
        f" — {state['files_done']}/{len(entries)} files, {left} left")
    total_ready = sum((e.get("stats") or {}).get("ready_active", 0) +
                      (e.get("stats") or {}).get("ready_inactive", 0)
                      for e in entries)
    total_extra = sum((e.get("stats") or {}).get("extracted", 0) for e in entries)
    total_queued = sum((e.get("stats") or {}).get("queued_for_extraction", 0)
                       for e in entries)
    log(f"  ready for Reoon : {total_ready:,} (+{total_extra:,} found by crawling)")
    log(f"  output          : {output_root}")
    if total_queued:
        log("")
        log(f"  {total_queued:,} store(s) with no email are queued for the "
            f"extractor — it is a")
        log(f"  separate process, so nothing here waited for it:")
        log(f"     python extract_queue.py list             what is waiting")
        log(f"     python extract_queue.py run --detach     start crawling")
        if not extract_queue.is_running():
            log(f"  (the queue runner is NOT going at the moment)")
    log("=" * 70)
    return state


def _rest(seconds, stopping, beat=None):
    """Sleep, but stay responsive to a STOP file and keep the heartbeat going."""
    end = time.time() + seconds
    while time.time() < end:
        if stopping():
            return
        if beat:
            beat(f"resting, {max(0, end - time.time()) / 60:.1f} min to go")
        time.sleep(min(5.0, max(0.1, end - time.time())))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _print_status(log=print):
    """Is it actually running? Checks the process, not just the state file."""
    logon = autostart.enabled(AUTOSTART_TASK)
    watch = autostart.watchdog_exists(WATCHDOG_TASK)
    log(f"  restart at logon : {'ON' if logon else 'off'}"
        f"   (only fires when you LOG IN — not on wake from sleep)")
    log(f"  watchdog timer   : {'ON' if watch else 'off'}"
        f"   (covers sleep/wake and crashes: --install-watchdog)")

    runs = load_runs()
    if not runs:
        log("\nNo unattended runs registered yet.")
        return
    for run in runs:
        root = run.get("output_root", "")
        st = read_state(root) or {}
        alive, why = is_running(st)
        mark = "RUNNING " if alive else "NOT RUNNING"
        log("")
        log(f"  {mark}  {run.get('folder')}")
        log(f"     {why}")
        log(f"     progress : {st.get('files_done', 0)}/"
            f"{st.get('files_total', '?')} files")
        if st.get("current"):
            log(f"     file     : {os.path.basename(st['current'])}")
        if st.get("activity"):
            log(f"     doing    : {st['activity']}")
        if st.get("state") == "resting" and st.get("resume_at"):
            mins = max(0, (st["resume_at"] - time.time()) / 60)
            log(f"     resting  : carries on in {mins:.1f} min")
        if not alive and st.get("state") not in ("done", "stopped"):
            log(f"     -> restart it with:  python auto_pipeline.py --resume-all")
        log(f"     log      : {log_path(root)}")


def _watch(interval=5.0):
    """Live status until you press Ctrl+C."""
    try:
        while True:
            os.system("cls" if os.name == "nt" else "clear")
            print(f"Unattended runs — {_now()}   (Ctrl+C to leave; this only "
                  f"watches, it does not affect the run)")
            _print_status()
            time.sleep(interval)
    except KeyboardInterrupt:
        pass


def main() -> int:
    p = argparse.ArgumentParser(
        description="Run the whole pipeline over a folder of CSVs, unattended.")
    p.add_argument("folder", nargs="?", help="Folder to scan (subfolders included).")
    p.add_argument("--outdir", help="Where campaigns are written "
                                    "(default: <folder>/Processed).")
    p.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    p.add_argument("--pages", type=int, default=3,
                   help="Max pages per site when crawling for emails.")
    p.add_argument("--rest-minutes", type=float, default=DEFAULT_REST_MINUTES,
                   help="Break between files (0 = none). Default 4.")
    p.add_argument("--records-per-file", type=int, default=25000)
    p.add_argument("--noemail-per-file", type=int, default=25000)
    p.add_argument("--recheck-days", type=float, default=0,
                   help="Re-check cached domains older than N days (0 = never).")
    # Crawling is no longer part of a run: the no-email stores go on the
    # extraction queue instead, and extract_queue.py works through it in its
    # own process. --extract puts the old inline behaviour back for one run.
    p.add_argument("--extract", dest="extract_emails", action="store_true",
                   help="Crawl the no-email stores DURING this run, the old "
                        "way. Slow, and it is what got the IP rate-limited — "
                        "normally you want the queue instead.")
    p.add_argument("--no-extract", dest="extract_emails", action="store_false",
                   help="(the default now — kept so old commands still work)")
    p.set_defaults(extract_emails=False)
    p.add_argument("--no-queue", dest="queue_extraction", action="store_false",
                   help="Do not even queue the no-email stores. They are still "
                        "written to 04_Stores_Without_Email; queue them later "
                        "with:  extract_queue.py add <campaign>")
    # Unlike the wizard, the no-email rows are processed by DEFAULT here: the
    # point of an unattended run is to end up with addresses, and a store with
    # no email is exactly the one the crawler can rescue. Skipping them would
    # park the best candidates in a file nobody opens.
    p.add_argument("--skip-no-email", dest="include_no_email",
                   action="store_false",
                   help="Park the rows that have no email instead of checking "
                        "and crawling them.")
    p.add_argument("--no-cache", action="store_true",
                   help="Ignore the verified-domain cache.")
    p.add_argument("--no-dedupe", dest="dedupe", action="store_false")
    p.add_argument("--force", action="store_true",
                   help="start even if another run looks alive for this output "
                        "folder (only if you know it is really gone).")
    p.add_argument("--keep-roles", dest="reject_roles", action="store_false")
    p.add_argument("--resume-all", action="store_true",
                   help="Relaunch every unfinished run, then exit.")
    p.add_argument("--status", action="store_true",
                   help="Is it running? Checks the process itself, not just "
                        "the state file. Then exits.")
    p.add_argument("--watch", action="store_true",
                   help="Same as --status, refreshed every few seconds.")
    p.add_argument("--log", metavar="FOLDER", nargs="?", const="",
                   help="Print the tail of a run's log (default: the newest run).")
    p.add_argument("--stop", metavar="FOLDER",
                   help="Ask a running folder to stop after the current file.")
    p.add_argument("--install-autostart", action="store_true",
                   help="Resume unfinished runs at every Windows logon.")
    p.add_argument("--remove-autostart", action="store_true")
    p.add_argument("--install-watchdog", nargs="?", type=int, const=15,
                   metavar="MINUTES",
                   help="ALSO check every N minutes (default 15) and restart "
                        "the run if it is not going. Covers sleep/wake and "
                        "crashes, which the logon shortcut cannot.")
    p.add_argument("--remove-watchdog", action="store_true")
    p.add_argument("--list", action="store_true",
                   help="List the CSVs that would be processed, then exit.")
    args = p.parse_args()

    if args.install_autostart:
        path = autostart.enable(AUTOSTART_TASK, "auto_pipeline.py", ["--resume-all"])
        print(f"auto-resume installed: {path}")
        return 0
    if args.remove_autostart:
        autostart.disable(AUTOSTART_TASK)
        print("auto-resume removed.")
        return 0
    if args.install_watchdog:
        try:
            autostart.watchdog_install(WATCHDOG_TASK, "auto_pipeline.py",
                                       ["--resume-all"], args.install_watchdog)
            print(f"watchdog installed: checks every {args.install_watchdog} "
                  f"min and restarts the run if it is not going.\n"
                  f"  (it does nothing while the run is alive)")
        except Exception as e:
            print(f"could not install the watchdog: {e}")
            return 1
        return 0
    if args.remove_watchdog:
        autostart.watchdog_remove(WATCHDOG_TASK)
        print("watchdog removed.")
        return 0
    if args.status:
        _print_status()
        return 0
    if args.watch:
        _watch()
        return 0
    if args.log is not None:
        root = None
        if args.log:
            root = (os.path.abspath(args.outdir) if args.outdir else
                    os.path.join(os.path.abspath(args.log), "Processed"))
        else:
            runs = load_runs()
            root = runs[-1]["output_root"] if runs else None
        if not root or not os.path.isfile(log_path(root)):
            print("No log found. Start a run first, or pass its folder.")
            return 1
        with open(log_path(root), encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        print(f"--- last 40 lines of {log_path(root)} ---")
        print("".join(lines[-40:]))
        return 0
    if args.resume_all:
        resume_all()
        return 0
    if args.stop:
        root = args.outdir or os.path.join(os.path.abspath(args.stop), "Processed")
        os.makedirs(root, exist_ok=True)
        open(stop_path(root), "w").close()
        print(f"stop requested — it will finish the current file and exit.\n"
              f"  {stop_path(root)}")
        return 0

    if not args.folder or not os.path.isdir(args.folder):
        p.error("give a folder to process (or --resume-all / --status).")

    if args.list:
        for f in find_csvs(args.folder):
            print(f)
        return 0

    output_root = os.path.abspath(
        args.outdir or os.path.join(os.path.abspath(args.folder), "Processed"))
    try:                            # a leftover STOP would end the run at once
        os.remove(stop_path(output_root))
    except OSError:
        pass

    opts = {"workers": args.workers, "pages": args.pages,
            "rest_minutes": args.rest_minutes,
            "records_per_file": args.records_per_file,
            "noemail_per_file": args.noemail_per_file,
            "recheck_days": args.recheck_days,
            "extract_emails": args.extract_emails,
            "queue_extraction": args.queue_extraction,
            "include_no_email": args.include_no_email,
            # ^ default True — see the argument's help
            "no_cache": args.no_cache, "dedupe": args.dedupe,
            "force": args.force,
            "reject_roles": args.reject_roles}

    # Record how to start this again — that is what --resume-all re-issues.
    register_run(args.folder, output_root, [sys.executable, os.path.abspath(__file__),
                                            os.path.abspath(args.folder),
                                            "--outdir", output_root,
                                            "--workers", str(args.workers),
                                            "--pages", str(args.pages),
                                            "--rest-minutes", str(args.rest_minutes)]
                 + (["--extract"] if args.extract_emails else [])
                 + ([] if args.queue_extraction else ["--no-queue"]))
    run_folder(args.folder, output_root, opts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
