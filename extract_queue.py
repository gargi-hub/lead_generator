#!/usr/bin/env python3
"""
The email extraction queue — extraction, on its own, at its own pace.

WHY THIS EXISTS
---------------
Extraction used to be step 4 of the unattended pipeline: clean, check, sort,
then crawl every Active store that had no email, and only then move to the next
file. That was a mistake, and it cost us twice.

  * Speed. Steps 1-3 are cheap — one cached lookup per domain — while step 4
    downloads real pages from tens of thousands of real websites. Bolting them
    together meant the fast work waited on the slow work, and a folder that
    should take an hour took two or three DAYS. The Reoon-ready files, which
    were finished on day one, sat there unusable behind a crawl.

  * Blocking. A crawl that is being rate-limited ("429 Too Many Requests" —
    which is what Wix started sending us) needs to slow down and come back
    later. Inside the pipeline it could not: pausing meant pausing everything.

So extraction is separate now. The pipeline finishes its three fast steps and
QUEUES the campaign here; this runner drains the queue in its own process, at
its own speed, and can be stopped and restarted without touching the pipeline.
The output still lands in the campaign's 02_Active_Ready_For_Reoon folder, so
nothing downstream changes — only the timing does.

    python extract_queue.py list                  what is waiting
    python extract_queue.py run                   drain it (this is the worker)
    python extract_queue.py run --detach          ...in the background
    python extract_queue.py status                is it going, and how far
    python extract_queue.py watch                 the same, refreshing
    python extract_queue.py stop                  finish the file, then exit
    python extract_queue.py add "D:\\campaign"     queue a campaign by hand
    python extract_queue.py retry <path>          re-open a finished entry
    python extract_queue.py remove <path>         drop one entry
    python extract_queue.py clear --done          forget finished entries
    python extract_queue.py --install-autostart   drain the queue at every logon

PACING
------
Defaults are deliberately gentler than the old inline step: 6 workers, not 20,
one request per host per second and a ceiling across all hosts together. On top
of that the crawler's throttle watches for 429s and pauses a whole PLATFORM
when one starts pushing back (see crawler/throttle.py) — the Wix stores stand
still while the rest of the queue carries on.

A campaign that still has rate-limited sites when its crawl ends is not
finished: it goes back on the queue with a cooldown, and only the sites that
never answered are crawled next time.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import autostart
import email_extract_core as core
import email_verifier
import pipeline_layout as layout

_HERE = os.path.dirname(os.path.abspath(__file__))

QUEUE_FILE = os.environ.get("EXTRACT_QUEUE_FILE",
                            os.path.join(_HERE, ".extract_queue.json"))
LOCK_FILE = os.path.join(_HERE, ".extract_queue.lock")
STATUS_FILE = os.path.join(_HERE, ".extract_queue_status.json")
STOP_FILE = os.path.join(_HERE, ".extract_queue.STOP")
LOG_FILE = os.path.join(_HERE, "logs", "extract_queue.txt")

AUTOSTART_TASK = "EmailExtractQueue_Drain"
WATCHDOG_TASK = "EmailExtractQueue_Watchdog"

# Gentle by default — see the module docstring. Every one of these can be
# raised on the command line if a run is behaving.
DEFAULT_WORKERS = core.DEFAULT_WORKERS          # 6
DEFAULT_PAGES = 3
DEFAULT_REST_MINUTES = 2.0                      # breather between campaigns
DEFAULT_HOST_INTERVAL = 1.0                     # seconds between hits on one host
DEFAULT_MAX_RPS = 8.0                           # across every host together

# A campaign left holding rate-limited sites waits this long (times the number
# of attempts) before it comes round again, and is given up on after so many.
REQUEUE_COOLDOWN_MINUTES = 30.0
MAX_ATTEMPTS = 5

# Within one crawl, a site that answers 429 is tried again this many times
# before it is left for the next pass — see email_extract_core.run_extraction.
DEFAULT_RETRY_ROUNDS = core.DEFAULT_RETRY_ROUNDS
DEFAULT_RETRY_COOLDOWN = core.DEFAULT_RETRY_COOLDOWN

STATES_OPEN = ("pending", "running")
STATES_OVER = ("done", "given_up", "error")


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


def make_logger(echo=True):
    """Append to the queue's log, and to the console unless told not to."""
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

    def log(msg=""):
        line = str(msg)
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if echo:
            try:
                print(line, flush=True)
            except Exception:
                pass
    return log


def _fmt_when(ts):
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts)).strftime("%d %b %H:%M")


def _short(path, keep=52):
    path = str(path or "")
    return path if len(path) <= keep else "..." + path[-(keep - 3):]


# --------------------------------------------------------------------------- #
# The queue itself
# --------------------------------------------------------------------------- #
# One JSON list, keyed by the folder of no-email CSVs an entry crawls. It is
# read and written whole: the file is small (one entry per campaign) and only
# one runner is ever allowed to touch it.

def load_queue() -> list:
    q = _read_json(QUEUE_FILE, [])
    return q if isinstance(q, list) else []


def save_queue(entries) -> None:
    _write_json(QUEUE_FILE, list(entries))


def _key(path) -> str:
    return os.path.abspath(str(path)).rstrip("\\/").lower()


def find_entry(entries, path):
    key = _key(path)
    for e in entries:
        if _key(e.get("input_dir", "")) == key or _key(e.get("campaign", "")) == key:
            return e
    return None


def enqueue(campaign_dir, *, input_dir=None, output_dir=None, sites=0,
            source="", redo=False, log=None) -> dict | None:
    """Put one campaign's no-email stores on the queue. Idempotent.

    This is what the pipeline calls instead of crawling. It writes nothing but
    the queue entry — a few milliseconds — so an unattended folder run keeps
    moving at the speed of its cheap steps.

    Returns the entry, or None if there was nothing to queue.
    """
    campaign_dir = os.path.abspath(campaign_dir)
    input_dir = os.path.abspath(input_dir or
                                os.path.join(campaign_dir, layout.DIR_NO_EMAIL))
    output_dir = os.path.abspath(output_dir or
                                 os.path.join(campaign_dir, layout.DIR_ACTIVE_READY))
    if not os.path.isdir(input_dir):
        return None
    if not core.find_input_csvs(input_dir):
        return None                     # nothing without an email — nothing to do

    if not sites:
        # Only for a hand-added campaign: the pipeline always knows the count
        # and passes it, so this never costs an unattended run anything.
        sites = _count_rows(core.find_input_csvs(input_dir))

    entries = load_queue()
    entry = find_entry(entries, input_dir)
    if entry is not None:
        # Already known. A finished one is re-opened (the pipeline has just
        # written more no-email files into it); a waiting one is left alone.
        if entry.get("state") in STATES_OVER or redo:
            entry.update({"state": "pending", "not_before": 0, "attempts": 0,
                          "requeued_at": time.time(), "redo": bool(redo),
                          "sites": sites or entry.get("sites", 0)})
            save_queue(entries)
            if log:
                log(f"   re-opened in the extraction queue: {_short(input_dir)}")
        return entry

    entry = {
        "campaign": campaign_dir,
        "input_dir": input_dir,
        "output_dir": output_dir,
        "source": source,
        "sites": int(sites or 0),
        "state": "pending",
        "attempts": 0,
        "not_before": 0,
        "redo": bool(redo),
        "queued_at": time.time(),
    }
    entries.append(entry)
    save_queue(entries)
    if log:
        log(f"   queued for extraction ({sites} site(s)): {_short(input_dir)}")
    return entry


def _count_rows(files) -> int:
    """Rows across these CSVs, minus their header. Best effort — a count that
    cannot be read is simply not shown."""
    n = 0
    for path in files:
        try:
            with open(path, "rb") as f:
                n += max(0, sum(1 for _ in f) - 1)
        except OSError:
            pass
    return n


def enqueue_tree(root, *, redo=False, log=None) -> list:
    """Queue every campaign under `root` — anything with a 04 folder that still
    has CSVs in it.

    This is how the campaigns produced BEFORE the queue existed get crawled:
    point it at the output root of a finished run and everything that was left
    without an address goes on the queue at once.
    """
    root = os.path.abspath(root)
    queued = []
    for dirpath, dirnames, _files in os.walk(root):
        if os.path.basename(dirpath) != layout.DIR_NO_EMAIL:
            continue
        dirnames[:] = []                       # nothing nested inside a 04
        entry = enqueue(os.path.dirname(dirpath), input_dir=dirpath,
                        redo=redo, log=log)
        if entry is not None:
            queued.append(entry)
    return queued


def _update(entry, **fields):
    """Write one entry's fields back to the queue file on disk.

    Re-read, patch, write: the runner is not the only thing that touches this
    file — a pipeline run adds to it while extraction is going.
    """
    entries = load_queue()
    hit = find_entry(entries, entry.get("input_dir", ""))
    if hit is None:
        entries.append(entry)
        hit = entry
    hit.update(fields)
    entry.update(fields)
    save_queue(entries)
    return hit


def next_entry(entries, now=None):
    """The oldest entry that is due. None if the queue is empty or all waiting."""
    now = now or time.time()
    due = [e for e in entries
           if e.get("state") == "pending" and float(e.get("not_before") or 0) <= now]
    if not due:
        return None
    return min(due, key=lambda e: float(e.get("queued_at") or 0))


def waiting_until(entries, now=None):
    """When the next not-yet-due entry becomes due, or None."""
    now = now or time.time()
    waits = [float(e.get("not_before") or 0) for e in entries
             if e.get("state") == "pending" and float(e.get("not_before") or 0) > now]
    return min(waits) if waits else None


# --------------------------------------------------------------------------- #
# One runner at a time
# --------------------------------------------------------------------------- #

def lock_holder():
    """The live runner's lock, or None. Clears the lock if the process is gone."""
    info = _read_json(LOCK_FILE)
    if not info:
        return None
    if autostart.pid_alive(info.get("pid")) and info.get("pid") != os.getpid():
        return info
    if info.get("pid") == os.getpid():
        return info
    try:
        os.remove(LOCK_FILE)            # stale — the process died
    except OSError:
        pass
    return None


def acquire_lock(log=print, force=False) -> bool:
    holder = lock_holder()
    if holder and holder.get("pid") != os.getpid() and not force:
        log(f"{_now()}  a queue runner is already going (pid {holder.get('pid')}).")
        log("  Not starting a second one — two crawlers on one IP is exactly "
            "what gets us rate-limited. Use --force only if it is really gone.")
        return False
    _write_json(LOCK_FILE, {"pid": os.getpid(), "started": time.time()})
    return True


def release_lock():
    info = _read_json(LOCK_FILE)
    if info and info.get("pid") == os.getpid():
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass


def is_running() -> bool:
    return lock_holder() is not None


def stop_requested() -> bool:
    return os.path.exists(STOP_FILE)


# --------------------------------------------------------------------------- #
# Draining the queue
# --------------------------------------------------------------------------- #

def run_queue(opts=None, log=None) -> dict:
    """Work through the queue until it is empty (or you stop it).

    One campaign at a time, on purpose: the crawler's politeness limits are
    per-process, and two campaigns at once would double the request rate they
    are there to hold down.
    """
    opts = dict(opts or {})
    log = log or make_logger()

    if not core.email_scraper.available():
        log(f"{_now()}  the crawler is not installed — nothing can be extracted.")
        log("  Set EMAIL_EXTRACTOR_DIR to the engine folder and try again.")
        return {"state": "error", "error": "crawler not available"}

    if not acquire_lock(log=log, force=opts.get("force")):
        return {"state": "busy"}

    try:
        os.remove(STOP_FILE)            # a leftover STOP would end it at once
    except OSError:
        pass

    workers = int(opts.get("workers", DEFAULT_WORKERS))
    pages = int(opts.get("pages", DEFAULT_PAGES))
    rest = float(opts.get("rest_minutes", DEFAULT_REST_MINUTES))
    once = bool(opts.get("once"))
    reject_roles = (email_verifier.load_reject_roles()
                    if opts.get("reject_roles", True) else None)

    state = {"pid": os.getpid(), "state": "running", "started_at": time.time(),
             "updated_at": time.time(), "current": "", "activity": "",
             "campaigns_done": 0, "emails_found": 0}

    def publish(**fields):
        state.update(fields)
        state["updated_at"] = time.time()
        _write_json(STATUS_FILE, state)

    publish()
    log("=" * 70)
    log(f"{_now()}  EXTRACTION QUEUE — draining")
    log(f"  workers : {workers}   pages/site: {pages}")
    log(f"  pacing  : {opts.get('host_interval', DEFAULT_HOST_INTERVAL):g}s per host, "
        f"max {opts.get('max_rps', DEFAULT_MAX_RPS):g} requests/sec overall")
    log(f"  rest    : {rest:g} min between campaigns")
    log("=" * 70)

    done_count = 0
    try:
        while True:
            if stop_requested():
                log(f"{_now()}  STOP requested — leaving the rest of the queue.")
                break

            entries = load_queue()
            entry = next_entry(entries)
            if entry is None:
                until = waiting_until(entries)
                if until and not once:
                    mins = max(0.0, (until - time.time()) / 60)
                    log(f"{_now()}  nothing due — next campaign is cooling down, "
                        f"{mins:.0f} min to go")
                    publish(state="waiting", activity=f"cooling down, {mins:.0f} min",
                            resume_at=until)
                    if not _sleep_until(until, stop_requested):
                        break
                    continue
                log(f"{_now()}  queue empty — nothing left to extract.")
                break

            done_count += _run_one(entry, workers=workers, pages=pages,
                                   reject_roles=reject_roles, opts=opts,
                                   publish=publish, log=log)

            if once:
                break
            entries = load_queue()
            if rest > 0 and next_entry(entries) is not None and not stop_requested():
                log(f"{_now()}  resting {rest:g} min before the next campaign")
                publish(state="resting", activity=f"resting {rest:g} min",
                        resume_at=time.time() + rest * 60)
                if not _sleep_until(time.time() + rest * 60, stop_requested):
                    break
                publish(state="running", activity="", resume_at=0)
    finally:
        release_lock()
        try:
            os.remove(STOP_FILE)
        except OSError:
            pass

    entries = load_queue()
    left = sum(1 for e in entries if e.get("state") in STATES_OPEN)
    publish(state="stopped" if stop_requested() or left else "done",
            current="", activity="", campaigns_done=done_count)
    log("")
    log("=" * 70)
    log(f"{_now()}  queue run finished — {done_count} campaign(s) extracted, "
        f"{left} still waiting")
    log("=" * 70)
    return dict(state)


def _run_one(entry, *, workers, pages, reject_roles, opts, publish, log) -> int:
    """Extract one queued campaign. Returns 1 if it finished, 0 otherwise."""
    input_dir = entry.get("input_dir", "")
    output_dir = entry.get("output_dir", "")
    name = os.path.basename(str(entry.get("campaign") or input_dir).rstrip("\\/"))

    files = core.find_input_csvs(input_dir)
    if not files:
        log(f"{_now()}  {name}: no CSVs left to crawl — marking done.")
        _update(entry, state="done", finished_at=time.time())
        return 0

    attempts = int(entry.get("attempts") or 0) + 1
    _update(entry, state="running", attempts=attempts, started_at=time.time())
    log("")
    log("-" * 70)
    log(f"{_now()}  CAMPAIGN: {name}   (attempt {attempts})")
    log(f"  from : {input_dir}")
    log(f"  into : {output_dir}")
    log(f"  files: {len(files)}")

    def on_progress(status):
        st = status.get("state", "")
        if st == "cooling_down":
            activity = (f"{name}: waiting out a rate limit "
                        f"({status.get('rate_limited', 0)} site(s) left)")
        else:
            activity = (f"{name}: {status.get('files_done', 0)}/"
                        f"{status.get('files_total', 0)} files"
                        if "files_total" in status else
                        f"{name}: {status.get('done', 0)}/{status.get('total', 0)} sites, "
                        f"{status.get('found', 0)} found")
        publish(current=input_dir, activity=activity)

    try:
        summary = core.run_extraction_files(
            files, output_dir, workers=workers, pages=pages,
            only_missing=True, prefilter=True, reject_roles=reject_roles,
            dedupe=opts.get("dedupe", True),
            host_interval=opts.get("host_interval", DEFAULT_HOST_INTERVAL),
            max_rps=opts.get("max_rps", DEFAULT_MAX_RPS),
            retry_rounds=opts.get("retry_rounds", DEFAULT_RETRY_ROUNDS),
            retry_cooldown=opts.get("retry_cooldown", DEFAULT_RETRY_COOLDOWN),
            # Set per entry, by `add --redo`, and only honoured on the first
            # attempt: a retry must continue, not start over.
            redo=bool(entry.get("redo")) and attempts == 1,
            should_stop=stop_requested, progress_cb=on_progress, log=log)
    except Exception as e:
        log(f"{_now()}  {name}: FAILED — {type(e).__name__}: {e}")
        _update(entry, state="error", error=f"{type(e).__name__}: {e}",
                finished_at=time.time())
        return 0

    found = sum(int(p.get("emails") or 0) for p in summary.get("per_file", []))
    st = summary.get("state")

    if st == "stopped":
        log(f"{_now()}  {name}: stopped — stays on the queue, continues next run.")
        _update(entry, state="pending", found=found)
        return 0

    if st == "rate_limited":
        if attempts >= MAX_ATTEMPTS:
            log(f"{_now()}  {name}: still rate-limited after {attempts} attempts "
                f"— parking it. Run 'extract_queue.py retry' when the block "
                f"has cleared, or lower --max-rps.")
            _update(entry, state="given_up", found=found,
                    finished_at=time.time())
            return 0
        wait_min = REQUEUE_COOLDOWN_MINUTES * attempts
        log(f"{_now()}  {name}: rate-limited — back on the queue, "
            f"retrying in {wait_min:.0f} min "
            f"(only the sites that never answered)")
        _update(entry, state="pending", found=found,
                not_before=time.time() + wait_min * 60)
        return 0

    log(f"{_now()}  {name}: DONE — {found} address(es) added to "
        f"{layout.DIR_ACTIVE_READY}")
    _update(entry, state="done", found=found, finished_at=time.time())
    return 1


def _sleep_until(when, stopping) -> bool:
    """Wait until `when`. False if a stop was asked for in the meantime."""
    while time.time() < when:
        if stopping():
            return False
        time.sleep(min(5.0, max(0.1, when - time.time())))
    return True


# --------------------------------------------------------------------------- #
# Starting it in the background
# --------------------------------------------------------------------------- #

def runner_cmd(opts=None) -> list:
    opts = dict(opts or {})
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.name == "nt" and os.path.isfile(pyw):
        exe = pyw
    cmd = [exe, os.path.abspath(__file__), "run",
           "--workers", str(opts.get("workers", DEFAULT_WORKERS)),
           "--pages", str(opts.get("pages", DEFAULT_PAGES)),
           "--rest-minutes", str(opts.get("rest_minutes", DEFAULT_REST_MINUTES)),
           "--host-interval", str(opts.get("host_interval", DEFAULT_HOST_INTERVAL)),
           "--max-rps", str(opts.get("max_rps", DEFAULT_MAX_RPS))]
    return cmd


def start_detached(opts=None, log=print) -> bool:
    """Launch the runner as its own process and return immediately."""
    if is_running():
        log("a queue runner is already going — nothing to start.")
        return False
    flags = (0x00000008 | 0x00000200) if os.name == "nt" else 0
    try:
        subprocess.Popen(runner_cmd(opts), cwd=_HERE, close_fds=True,
                         creationflags=flags)
    except Exception as e:
        log(f"could not start the queue runner: {e}")
        return False
    log("queue runner started in the background.")
    log(f"  watch it with:  python extract_queue.py watch")
    return True


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

def print_queue(log=print):
    entries = load_queue()
    if not entries:
        log("The extraction queue is empty.")
        return
    now = time.time()
    log(f"{len(entries)} entr(y/ies) in the extraction queue:\n")
    log(f"  {'state':<11} {'sites':>7}  {'found':>6}  campaign")
    log(f"  {'-' * 11} {'-' * 7}  {'-' * 6}  {'-' * 40}")
    for e in entries:
        state = e.get("state", "?")
        nb = float(e.get("not_before") or 0)
        if state == "pending" and nb > now:
            state = f"waiting {max(0, (nb - now) / 60):.0f}m"
        name = os.path.basename(str(e.get("campaign") or e.get("input_dir")).rstrip("\\/"))
        log(f"  {state:<11} {e.get('sites', 0):>7}  {e.get('found', 0):>6}  {name}")
        log(f"  {'':<11} {'':>7}  {'':>6}  {_short(e.get('input_dir', ''), 64)}")
    pend = sum(1 for e in entries if e.get("state") in STATES_OPEN)
    log(f"\n{pend} waiting to be crawled. "
        f"{'Runner is going.' if is_running() else 'Runner is NOT going — python extract_queue.py run'}")


def print_status(log=print):
    st = _read_json(STATUS_FILE) or {}
    running = is_running()
    log(f"  runner        : {'RUNNING' if running else 'not running'}")
    log(f"  drain at logon: {'ON' if autostart.enabled(AUTOSTART_TASK) else 'off'}")
    if st:
        log(f"  state         : {st.get('state', '?')}")
        if st.get("activity"):
            log(f"  doing         : {st['activity']}")
        if st.get("resume_at"):
            mins = max(0, (float(st["resume_at"]) - time.time()) / 60)
            log(f"  waiting       : carries on in {mins:.1f} min")
        log(f"  campaigns done: {st.get('campaigns_done', 0)}")
        log(f"  last update   : {_fmt_when(st.get('updated_at'))}")
    entries = load_queue()
    waiting = sum(1 for e in entries if e.get("state") in STATES_OPEN)
    limited = sum(1 for e in entries if e.get("state") == "given_up")
    log(f"  queue         : {waiting} waiting, {len(entries)} total"
        + (f", {limited} parked (still blocked)" if limited else ""))
    if not running and waiting:
        log("\n  Start it with:  python extract_queue.py run --detach")
    log(f"\n  log: {LOG_FILE}")


def watch(interval=5.0):
    try:
        while True:
            os.system("cls" if os.name == "nt" else "clear")
            print(f"Email extraction queue — {_now()}   (Ctrl+C to leave; "
                  f"this only watches, it does not affect the run)\n")
            print_status()
            print()
            print_queue()
            time.sleep(interval)
    except KeyboardInterrupt:
        pass


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    p = argparse.ArgumentParser(
        description="The email extraction queue — separate from the pipeline.")
    sub = p.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="Work through the queue.")
    run.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                     help=f"Sites crawled at once (default {DEFAULT_WORKERS}; "
                          f"the pipeline's 20 is what got us rate-limited).")
    run.add_argument("--pages", type=int, default=DEFAULT_PAGES,
                     help="Max downloads per site (homepage + contact pages).")
    run.add_argument("--rest-minutes", type=float, default=DEFAULT_REST_MINUTES,
                     help="Break between campaigns (0 = none).")
    run.add_argument("--host-interval", type=float, default=DEFAULT_HOST_INTERVAL,
                     help="Seconds between two requests to the SAME host.")
    run.add_argument("--max-rps", type=float, default=DEFAULT_MAX_RPS,
                     help="Ceiling on requests per second across all hosts.")
    run.add_argument("--retry-rounds", type=int, default=DEFAULT_RETRY_ROUNDS,
                     help="Times a rate-limited site is tried again within one "
                          "crawl before it is left for the next pass.")
    run.add_argument("--retry-cooldown", type=float, default=DEFAULT_RETRY_COOLDOWN,
                     help="Seconds to wait before such a retry (the throttle "
                          "overrides this when it knows better).")
    run.add_argument("--once", action="store_true",
                     help="Do one campaign and exit.")
    run.add_argument("--detach", action="store_true",
                     help="Start it in the background and return at once.")
    run.add_argument("--keep-roles", dest="reject_roles", action="store_false",
                     help="Keep role addresses (info@, sales@) when filtering.")
    run.add_argument("--no-dedupe", dest="dedupe", action="store_false")
    run.add_argument("--force", action="store_true",
                     help="Start even if another runner looks alive.")

    add = sub.add_parser("add", help="Queue a campaign folder by hand.")
    add.add_argument("folder", help="A campaign folder, or a folder of "
                                    "no-email CSVs to crawl.")
    add.add_argument("--outdir", help="Where the found emails go (default: the "
                                      "campaign's 02_Active_Ready_For_Reoon).")
    add.add_argument("--redo", action="store_true",
                     help="Crawl it again from scratch, ignoring extraction "
                          "output that is already there. For campaigns "
                          "extracted while the IP was rate-limited: those runs "
                          "recorded blocked sites as having no address, so the "
                          "output looks finished and the sites are lost in it.")
    add.add_argument("--recursive", "-r", action="store_true",
                     help="Queue EVERY campaign under this folder — for the "
                          "output root of a finished pipeline run, or a whole "
                          "drive of campaigns crawled before the queue existed.")

    sub.add_parser("list", help="Show the queue.")
    sub.add_parser("status", help="Is the runner going, and how far along.")
    sub.add_parser("watch", help="Status, refreshed every few seconds.")
    sub.add_parser("stop", help="Finish the current file, then exit.")

    rt = sub.add_parser("retry", help="Put a finished/parked entry back on.")
    rt.add_argument("folder")

    rm = sub.add_parser("remove", help="Drop one entry from the queue.")
    rm.add_argument("folder")

    cl = sub.add_parser("clear", help="Forget entries.")
    cl.add_argument("--done", action="store_true",
                    help="Only the finished ones (recommended).")
    cl.add_argument("--all", action="store_true", help="Everything.")

    p.add_argument("--install-autostart", action="store_true",
                   help="Drain the queue automatically at every Windows logon.")
    p.add_argument("--remove-autostart", action="store_true")
    p.add_argument("--install-watchdog", nargs="?", type=int, const=30,
                   metavar="MINUTES",
                   help="Also check every N minutes (default 30) and restart "
                        "the runner if it is not going.")
    p.add_argument("--remove-watchdog", action="store_true")
    args = p.parse_args()

    if args.install_autostart:
        print(f"auto-drain installed: "
              f"{autostart.enable(AUTOSTART_TASK, 'extract_queue.py', ['run'])}")
        return 0
    if args.remove_autostart:
        autostart.disable(AUTOSTART_TASK)
        print("auto-drain removed.")
        return 0
    if args.install_watchdog:
        try:
            autostart.watchdog_install(WATCHDOG_TASK, "extract_queue.py",
                                       ["run"], args.install_watchdog)
            print(f"watchdog installed: checks every {args.install_watchdog} min.")
        except Exception as e:
            print(f"could not install the watchdog: {e}")
            return 1
        return 0
    if args.remove_watchdog:
        autostart.watchdog_remove(WATCHDOG_TASK)
        print("watchdog removed.")
        return 0

    cmd = args.cmd or "status"

    if cmd == "list":
        print_queue()
        return 0
    if cmd == "status":
        print_status()
        return 0
    if cmd == "watch":
        watch()
        return 0
    if cmd == "stop":
        if not is_running():
            print("no queue runner is going.")
            return 0
        open(STOP_FILE, "w").close()
        print("stop requested — it will finish the file in flight and exit.")
        return 0

    if cmd == "add":
        folder = os.path.abspath(args.folder)
        if args.recursive:
            found = enqueue_tree(folder, redo=args.redo, log=print)
            if not found:
                print(f"no campaigns with stores to crawl under {folder}")
                return 1
            total = sum(e.get("sites", 0) for e in found)
            print(f"\nqueued {len(found)} campaign(s), {total:,} site(s).")
            if not is_running():
                print("\nThe runner is not going. Start it with:\n"
                      "  python extract_queue.py run --detach")
            return 0
        # Point it at either a campaign folder or the no-email folder itself.
        noemail = os.path.join(folder, layout.DIR_NO_EMAIL)
        if os.path.isdir(noemail):
            entry = enqueue(folder, output_dir=args.outdir, redo=args.redo,
                            log=print)
        else:
            campaign = os.path.dirname(folder)
            entry = enqueue(campaign, input_dir=folder, output_dir=args.outdir,
                            redo=args.redo, log=print)
        if entry is None:
            print(f"nothing to queue in {folder} — no CSVs of stores without "
                  f"an email were found.")
            return 1
        print(f"queued: {entry['input_dir']}")
        print(f"  output -> {entry['output_dir']}")
        if not is_running():
            print("\nThe runner is not going. Start it with:\n"
                  "  python extract_queue.py run --detach")
        return 0

    if cmd in ("retry", "remove"):
        entries = load_queue()
        entry = find_entry(entries, args.folder)
        if entry is None:
            print(f"not in the queue: {args.folder}")
            return 1
        if cmd == "remove":
            entries.remove(entry)
            save_queue(entries)
            print(f"removed: {entry.get('input_dir')}")
        else:
            entry.update({"state": "pending", "attempts": 0, "not_before": 0})
            save_queue(entries)
            print(f"back on the queue: {entry.get('input_dir')}")
        return 0

    if cmd == "clear":
        entries = load_queue()
        if args.all:
            save_queue([])
            print(f"cleared all {len(entries)} entries.")
        elif args.done:
            keep = [e for e in entries if e.get("state") not in STATES_OVER]
            save_queue(keep)
            print(f"forgot {len(entries) - len(keep)} finished entr(y/ies).")
        else:
            print("say which: --done (finished only) or --all.")
            return 2
        return 0

    if cmd == "run":
        opts = {"workers": args.workers, "pages": args.pages,
                "rest_minutes": args.rest_minutes,
                "host_interval": args.host_interval, "max_rps": args.max_rps,
                "retry_rounds": args.retry_rounds,
                "retry_cooldown": args.retry_cooldown,
                "once": args.once, "reject_roles": args.reject_roles,
                "dedupe": args.dedupe, "force": args.force}
        if args.detach:
            return 0 if start_detached(opts) else 1
        run_queue(opts)
        return 0

    p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
