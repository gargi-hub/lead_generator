#!/usr/bin/env python3
"""
Shared email-extraction core used by BOTH the GUI (foreground) and the headless
background worker. Keeping the logic here means the two run modes behave
identically.

What it does, given an input CSV:
  * finds the URL and email columns,
  * for every row with a blank email (or every row, if only_missing=False),
    crawls the website (via email_scraper) to find an address,
  * fills found emails in (multi-email -> one row each); pass-through rows keep
    their email untouched.

Built for LONG runs:
  * Incremental output — each site's result is appended to the output CSV and
    flushed immediately, so a crash/close never loses completed work.
  * Resume — a `<output>.checkpoint` file lists already-crawled URLs; re-running
    with resume=True skips them and appends only the rest.
  * Status — `<output>.status.json` is rewritten atomically as it goes
    ({state, total, done, found, ...}) so any watcher (the GUI, or you) can see
    progress even if the launching window was closed.
  * Registry — every background job is recorded with the command that started
    it (see JOBS_FILE), so anything a reboot or a crash cut short can be
    restarted later: `email_extract_worker.py --resume-unfinished`.

Only addresses actually found on the site are written. Nothing is synthesised.
"""

from __future__ import annotations

import csv
import glob
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import autostart
import email_scraper
import email_verifier
import pipeline_layout as layout

URL_CANDIDATES = ("website", "domain", "url", "domain_url")

# The one file an extraction leaves behind. No folder is created for it: what
# the crawler finds is Reoon-ready, so it belongs with the rest of the campaign.
EXTRACTED_READY_NAME = layout.EXTRACTED_READY_FILENAME

# The extracted file sits in 02_Active_Ready_For_Reoon next to the verifier's
# own active_ready_NNN.csv, so it gets the SAME columns in the SAME order —
# both files are the same kind of thing and go to Reoon together. These are the
# trailing status columns; the rest comes from websitechk.KEEP_COLUMNS.
READY_EXTRA_COLUMNS = ("Status", "Status Code",
                       "vr_status", "vr_role", "vr_disposable")

# Columns the crawl adds for its own bookkeeping. They are dropped from the
# final file — every row in it has an email, so there is nothing to report.
WORKING_COLUMNS = ("scrape_status",)

# Crawling is not the website check. The check asks one cheap question per
# domain and is answered from the cache most of the time; a crawl downloads
# real pages from real sites, and doing twenty of those at once from one IP is
# what produced "Too Many Requests". Extraction therefore runs with its own,
# much smaller, worker count — never the pipeline's.
DEFAULT_WORKERS = 6

# Sites that came back rate-limited are crawled again this many times, waiting
# out the cooldown in between. Whatever is still rate-limited after that stays
# unfinished and is picked up by the next run.
DEFAULT_RETRY_ROUNDS = 3
DEFAULT_RETRY_COOLDOWN = 300.0        # seconds, when the throttle has no better idea


def ready_fieldnames(fieldnames):
    """The columns of a finished ready-for-Reoon file, in the verifier's order.

    Identical to what verifier_gui writes into active_ready_NNN.csv: website,
    email, whichever of KEEP_COLUMNS the data has, then the status columns.
    Falls back to 'whatever came in, minus our bookkeeping' if websitechk is
    not importable for some reason."""
    fields = [c for c in fieldnames if c not in WORKING_COLUMNS]
    try:
        # Imported here, not at module load: it pulls in pandas, and a run with
        # --no-prefilter never needs it.
        import websitechk
        return websitechk.keep_fields(fields + list(READY_EXTRA_COLUMNS),
                                      extra=READY_EXTRA_COLUMNS)
    except Exception:
        for extra in READY_EXTRA_COLUMNS:
            if extra not in fields:
                fields.append(extra)
        return fields

# Cap: a single domain never contributes more than this many emails to the final
# file. scrape_one returns emails best-first, so [:MAX_EMAILS_PER_DOMAIN] keeps
# the best ones.
MAX_EMAILS_PER_DOMAIN = 5


def domain_key(value: str) -> str:
    """Normalise a website/URL cell to a bare domain for per-domain grouping."""
    from urllib.parse import urlparse
    v = str(value or "").strip().lower()
    if "://" in v:
        v = urlparse(v).netloc
    v = v.split("/")[0].split(":")[0]
    if v.startswith("www."):
        v = v[4:]
    return v

# After crawling, the found emails are re-checked (syntax/disposable/role/dupe)
# and the good ones written to ONE final file next to the extracted output:
#   <name>_ready_for_reoon.csv
# Filtered emails (role/dupe/junk) are counted but NOT written (keeps it tidy).

def prefilter_found(output_path, *, reject_roles=None, dedupe=True,
                    records_per_file=25000, log=print):
    """Re-check the emails in an extracted CSV and write the good ones out.

    The result carries the SAME columns as the verifier's own ready files (see
    ready_fieldnames) — the crawl's bookkeeping columns are dropped. Returns
    counts. run_extraction then moves this over the raw extract, so the run
    leaves exactly one file behind."""
    base = output_path[:-4] if output_path.lower().endswith(".csv") else output_path
    if base.endswith("_extracted"):
        base = base[:-len("_extracted")]
    ready_path = base + "_ready_for_reoon.csv"

    with open(output_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])
    ecol = email_verifier.pick_email_column(fieldnames) or "emails"
    ucol = pick_url_column(fieldnames, None)
    # Same columns, same order, as the verifier's active_ready_NNN.csv — this
    # file lands in the same folder and goes to Reoon with them.
    out_fields = ready_fieldnames(fieldnames)

    disposable = set(email_verifier.DISPOSABLE_DOMAINS)
    seen = set()
    per_domain = defaultdict(int)          # cap emails kept per website/domain
    n_ready = n_filtered = 0
    reasons = defaultdict(int)
    os.makedirs(os.path.dirname(os.path.abspath(ready_path)) or ".", exist_ok=True)

    with open(ready_path, "w", newline="", encoding="utf-8") as rf:
        w = csv.DictWriter(rf, fieldnames=out_fields, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            dk = domain_key(row.get(ucol, "")) if ucol else ""
            for em in email_verifier.extract_emails(row.get(ecol, "")):
                res = email_verifier.check(em, disposable, reject_roles)
                if dedupe and res.bucket == "clean":
                    if res.canonical in seen:
                        res.bucket, res.status = "rejected", "duplicate"
                    else:
                        seen.add(res.canonical)
                if res.bucket == "clean" and dk and per_domain[dk] >= MAX_EMAILS_PER_DOMAIN:
                    res.bucket, res.status = "rejected", "over_domain_cap"
                if res.bucket == "clean":
                    if dk:
                        per_domain[dk] += 1
                    w.writerow({**row, ecol: res.email, "vr_status": res.status,
                                "vr_role": "yes" if res.is_role else "",
                                "vr_disposable": "yes" if res.is_disposable else ""})
                    n_ready += 1
                else:
                    n_filtered += 1
                    reasons[res.status] += 1
    log(f"Pre-filter: {n_ready} ready for Reoon, {n_filtered} filtered "
        f"-> {ready_path}")
    return {"extracted_ready": n_ready, "extracted_filtered": n_filtered,
            "reasons": dict(reasons), "ready_path": ready_path}


def merge_extracted(folder, out_path, *, reject_roles=None, dedupe=True,
                    log=print):
    """Merge every extracted-email CSV in `folder` into ONE file, re-running
    validation (syntax/disposable/role) and GLOBAL dedupe across all files.

    Picks up this tool's own results (Extracted_Emails_Ready_For_Reoon*.csv)
    and the older `*_ready_for_reoon.csv` / `*_extracted.csv` names. Nothing
    else in the folder is touched — merging inside a campaign's 02 folder will
    not swallow the verifier's own active_ready_*.csv files.
    Columns are unioned across files. Returns a counts dict."""
    base = os.path.splitext(EXTRACTED_READY_NAME)[0]
    patterns = [f"{base}*.csv", "*_ready_for_reoon.csv", "*_extracted.csv"]
    files, source = [], ""
    for pattern in patterns:
        found = sorted(glob.glob(os.path.join(folder, pattern)))
        # A merge output from an earlier run must not be merged into itself.
        found = [f for f in found
                 if os.path.abspath(f) != os.path.abspath(out_path)]
        if found:
            files, source = found, pattern
            break
    if not files:
        raise FileNotFoundError(
            f"No extracted CSVs ({' / '.join(patterns)}) in {folder}")

    # read all rows; union column order across files
    all_rows, field_order, seen_fields = [], [], set()
    for fp in files:
        with open(fp, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for c in (reader.fieldnames or []):
                if c not in seen_fields:
                    seen_fields.add(c)
                    field_order.append(c)
            all_rows.extend(reader)

    ecol = email_verifier.pick_email_column(field_order) or "emails"
    ucol = pick_url_column(field_order, None)
    out_fields = ready_fieldnames(field_order)   # same columns as every other
                                                 # ready-for-Reoon file
    disposable = set(email_verifier.DISPOSABLE_DOMAINS)
    seen = set()
    per_domain = defaultdict(int)          # cap emails kept per website/domain
    n_ready = n_filtered = 0
    reasons = defaultdict(int)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)

    with open(out_path, "w", newline="", encoding="utf-8") as of:
        w = csv.DictWriter(of, fieldnames=out_fields, extrasaction="ignore")
        w.writeheader()
        for row in all_rows:
            dk = domain_key(row.get(ucol, "")) if ucol else ""
            for em in email_verifier.extract_emails(row.get(ecol, "")):
                res = email_verifier.check(em, disposable, reject_roles)
                if dedupe and res.bucket == "clean":
                    if res.canonical in seen:
                        res.bucket, res.status = "rejected", "duplicate"
                    else:
                        seen.add(res.canonical)
                if res.bucket == "clean" and dk and per_domain[dk] >= MAX_EMAILS_PER_DOMAIN:
                    res.bucket, res.status = "rejected", "over_domain_cap"
                if res.bucket == "clean":
                    if dk:
                        per_domain[dk] += 1
                    w.writerow({**row, ecol: res.email, "vr_status": res.status,
                                "vr_role": "yes" if res.is_role else "",
                                "vr_disposable": "yes" if res.is_disposable else ""})
                    n_ready += 1
                else:
                    n_filtered += 1
                    reasons[res.status] += 1

    log(f"Merged {len(files)} file(s) [{source}] -> {n_ready} unique valid "
        f"emails, {n_filtered} filtered -> {out_path}")
    return {"files": len(files), "source": source, "total_rows": len(all_rows),
            "ready": n_ready, "filtered": n_filtered, "reasons": dict(reasons),
            "out_path": out_path}


# --------------------------------------------------------------------------- #
# Sidecar file paths
# --------------------------------------------------------------------------- #

def status_path(output_path: str) -> str:
    return output_path + ".status.json"


def checkpoint_path(output_path: str) -> str:
    return output_path + ".checkpoint"


def stop_path(output_path: str) -> str:
    return output_path + ".STOP"


def done_path(output_path: str) -> str:
    return output_path + ".DONE.txt"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def pick_url_column(fieldnames, preferred):
    lower = {c.lower(): c for c in fieldnames if c}
    if preferred and preferred.lower() in lower:
        return lower[preferred.lower()]
    for cand in URL_CANDIDATES:
        if cand in lower:
            return lower[cand]
    return preferred


def _url_key(u) -> str:
    return str(u or "").strip().lower()


def _write_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def read_status(output_path: str):
    """Return the status dict for a job, or None if not present/unreadable."""
    try:
        with open(status_path(output_path), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Job registry — what is running, and what never finished
# --------------------------------------------------------------------------- #
# Every background job records the exact command that started it. That is what
# makes an interrupted run restartable: a power cut, a reboot or a killed
# process leaves the job in the registry with state "running" and a stale
# timestamp, and re-issuing its command resumes it from its own checkpoint (no
# site is ever crawled twice).
#
# Shared by the GUI and the headless worker so both see the same list.

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
# The GUI and every worker process it spawns MUST agree on this path, or a
# finished job would not be stamped and would look resumable forever. Override
# with EXTRACTOR_JOBS_FILE (it is inherited by the detached workers).
JOBS_FILE = os.environ.get(
    "EXTRACTOR_JOBS_FILE", os.path.join(_THIS_DIR, ".extractor_jobs.json"))

# A job in one of these states is over and is never auto-resumed. "stopped"
# counts as over on purpose — you asked it to stop.
FINISHED_STATES = ("done", "stopped")


def load_jobs() -> list:
    """Every registered job, newest last. [] if the registry is missing."""
    try:
        with open(JOBS_FILE, encoding="utf-8") as f:
            jobs = json.load(f)
        return jobs if isinstance(jobs, list) else []
    except Exception:
        return []


def save_jobs(jobs) -> None:
    try:
        _write_json_atomic(JOBS_FILE, list(jobs))
    except Exception:
        pass


def register_job(output_path, input_path=None, cmd=None, kind="file") -> None:
    """Record a launched job (replacing any earlier entry for the same output).

    `cmd` is the argv that started it — store it and the job can be restarted
    later, by the GUI button or automatically after a reboot.
    """
    key = os.path.abspath(output_path)
    jobs = [j for j in load_jobs() if j.get("output") != key]
    jobs.append({"kind": kind, "input": input_path, "output": key,
                 "cmd": list(cmd) if cmd else None, "started": time.time()})
    save_jobs(jobs)


def forget_job(output_path) -> None:
    key = os.path.abspath(output_path)
    save_jobs([j for j in load_jobs() if j.get("output") != key])


def mark_job_finished(output_path, state) -> None:
    """Stamp a job's final state into the registry.

    Needed because a completed single-file run DELETES its status.json (the
    whole point of that mode is to leave one file behind). Without this stamp a
    finished job would read as "unknown" and get restarted."""
    key = os.path.abspath(output_path)
    jobs = load_jobs()
    hit = False
    for job in jobs:
        if job.get("output") == key:
            job["final_state"] = state
            job["finished_at"] = time.time()
            hit = True
    if hit:
        save_jobs(jobs)


def job_state(job) -> str:
    """'done' / 'stopped' / 'running' / 'error' / 'unknown' for one job.

    The recorded final_state is checked FIRST for both kinds of job, because a
    finished run tidies its bookkeeping files away — without the stamp, a
    completed job would read as "unknown" and be restarted forever."""
    out = job.get("output", "")
    if job.get("final_state"):
        return job["final_state"]
    if job.get("kind") == "folder":
        st = read_batch_status(out) or {}
    elif os.path.exists(done_path(out)):
        return "done"
    else:
        st = read_status(out) or {}

    state = st.get("state") or "unknown"
    # "running" in a file only means nobody got to write "done". Check the
    # process before believing it, or a job killed by a power cut looks busy
    # forever and never shows up as something you need to resume.
    if state == "running" and not autostart.pid_alive(st.get("pid")):
        return "interrupted"
    return state


def unfinished_jobs() -> list:
    """Jobs that were interrupted and CAN be restarted — i.e. not finished, not
    deliberately stopped, not still running, and with a command to re-issue.

    "still running" matters: job_state() only reports "running" when the process
    is genuinely alive, and relaunching one of those would put two workers on
    the same output file."""
    out = []
    for job in load_jobs():
        if not job.get("cmd"):
            continue
        if job_state(job) in FINISHED_STATES + ("running",):
            continue
        if not os.path.isfile(str(job.get("input") or "")) and \
                job.get("kind") == "file":
            continue                     # input has gone away — nothing to do
        out.append(job)
    return out


def _cooldown_hint(fallback, round_no) -> float:
    """How long to wait before the next retry round.

    The throttle already knows: if it has paused a platform, the longest pause
    still in force IS the right wait. Only when it has nothing to say do we fall
    back to a fixed, lengthening delay.
    """
    try:
        paused = email_scraper.throttle_snapshot().get("paused_platforms") or {}
        longest = max(paused.values()) if paused else 0
    except Exception:
        longest = 0
    return float(max(longest, fallback * round_no)) + 5.0


def _wait_out(seconds, stopping) -> bool:
    """Sleep in slices. False if a stop was asked for while we waited."""
    end = time.time() + seconds
    while time.time() < end:
        if stopping():
            return False
        time.sleep(min(2.0, max(0.1, end - time.time())))
    return True


def _load_checkpoint(output_path: str) -> set:
    p = checkpoint_path(output_path)
    if not os.path.exists(p):
        return set()
    try:
        with open(p, encoding="utf-8") as f:
            return {line.strip() for line in f if line.strip()}
    except Exception:
        return set()


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #

def run_extraction(input_path, output_path, *, url_col="website",
                   email_col="emails", workers=DEFAULT_WORKERS, pages=3,
                   only_missing=True, resume=True, progress_cb=None,
                   should_stop=None, prefilter=False, reject_roles=None,
                   dedupe=True, google_fallback=False, single_file=True,
                   retry_rounds=DEFAULT_RETRY_ROUNDS,
                   retry_cooldown=DEFAULT_RETRY_COOLDOWN,
                   host_interval=None, max_rps=None, log=None):
    """Crawl + fill emails. Returns a summary dict.

    progress_cb(status_dict) — optional, called periodically (for the GUI).
    should_stop() -> bool    — optional, checked between sites for a clean stop.
    prefilter                — if True, after a full crawl the found emails are
                               re-checked and the good ones written to a separate
                               <name>_ready_for_reoon.csv beside the output.

    RATE LIMITING
    -------------
    A site that answers "429 Too Many Requests" was never read, so it is NOT
    written as a store without an email and NOT checkpointed — it is put aside
    and crawled again in a retry round, after the cooldown the throttle is
    holding (crawler/throttle.py). Anything still rate-limited when the rounds
    run out leaves the run in state "rate_limited": the checkpoint and partial
    output stay on disk, so the next run picks up exactly those sites and
    nothing else. That is the difference between "no email on this site" and
    "we were knocking too fast" — which used to be recorded as the same thing.
    """
    started = time.time()
    log = log or (lambda _msg: None)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)

    # Google search is the only recovery fallback, and it is opt-in. Sites the
    # crawl leaves empty stay empty — no invented role addresses.
    try:
        email_scraper.set_options(google_fallback=google_fallback,
                                  host_interval=host_interval, max_rps=max_rps)
    except Exception:
        pass

    def _stopping():
        return bool(should_stop and should_stop()) or             os.path.exists(stop_path(output_path))

    # So a platform-wide pause ends the moment you press Stop, and so the
    # "pausing every wix site for 5 min" notices reach the run's log instead of
    # vanishing into a silent slowdown.
    try:
        email_scraper.set_throttle_hooks(stop_check=_stopping,
                                         logger=lambda m: log(f"   throttle: {m}"))
    except Exception:
        pass

    # Filled in as the run goes; every emit carries them so a watcher can see
    # "waiting out a rate limit" instead of an unexplained stall.
    extra = {"rate_limited": 0, "retry_round": 0, "resume_at": 0}

    def emit(state, done, total, found, added, empty):
        data = {
            "state": state, "input": input_path, "output": output_path,
            "total": total, "done": done, "found": found,
            "emails_added": added, "still_empty": empty,
            "pid": os.getpid(), "started_at": started, "updated_at": time.time(),
            **extra,
        }
        _write_json_atomic(status_path(output_path), data)
        if progress_cb:
            try:
                progress_cb(data)
            except Exception:
                pass
        return data

    # ---- read input ------------------------------------------------------ #
    with open(input_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])

    ucol = pick_url_column(fieldnames, url_col)
    ecol = email_verifier.pick_email_column(fieldnames) or email_col
    if ecol not in fieldnames:
        fieldnames = fieldnames + [ecol]
    out_fields = fieldnames + (["scrape_status"]
                               if "scrape_status" not in fieldnames else [])

    def is_blank(r):
        return str(r.get(ecol, "") or "").strip() == ""

    # ---- group rows by the URL we'll crawl ------------------------------- #
    key_to_url, key_to_rows = {}, defaultdict(list)
    crawl_keys_order, pass_rows = [], []
    for r in rows:
        u = str(r.get(ucol, "") or "").strip()
        crawl_it = (is_blank(r) if only_missing else True) and bool(u)
        if crawl_it:
            k = _url_key(u)
            if k not in key_to_url:
                key_to_url[k] = u
                crawl_keys_order.append(k)
            key_to_rows[k].append(r)
        else:
            pass_rows.append(r)

    total = len(crawl_keys_order)

    # ---- resume bookkeeping ---------------------------------------------- #
    done_keys = _load_checkpoint(output_path) if resume else set()
    fresh_output = (not resume) or (not os.path.exists(output_path))
    if not resume:
        for p in (checkpoint_path(output_path), done_path(output_path)):
            try:
                os.remove(p)
            except OSError:
                pass
        done_keys = set()

    remaining = [k for k in crawl_keys_order if k not in done_keys]

    # counters (best-effort; on resume we can't recover prior found/added)
    found = added = empty = 0
    done = len(done_keys)

    out_mode = "w" if fresh_output else "a"
    ckpt = open(checkpoint_path(output_path), "a", encoding="utf-8")

    stopped = False
    with open(output_path, out_mode, newline="", encoding="utf-8") as out_f:
        writer = csv.DictWriter(out_f, fieldnames=out_fields,
                                extrasaction="ignore")
        if fresh_output:
            writer.writeheader()
            # pass-through rows (had an email, or excluded) written up front
            for r in pass_rows:
                nr = dict(r)
                nr["scrape_status"] = "" if is_blank(r) else "had_email"
                writer.writerow(nr)
            out_f.flush()

        emit("running", done, total, found, added, empty)

        def crawl_round(keys):
            """Crawl these sites. Returns the ones that came back rate-limited.

            A rate-limited site is written NOWHERE and checkpointed NOT AT ALL:
            as far as the output is concerned it has not been crawled yet, which
            is the truth. Everything else is written and checkpointed as it
            completes, exactly as before."""
            nonlocal found, added, empty, done, stopped
            deferred = []
            if not keys:
                return deferred
            with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                futs = {ex.submit(email_scraper.scrape_one, key_to_url[k], pages): k
                        for k in keys}
                try:
                    for fut in as_completed(futs):
                        if _stopping():
                            stopped = True
                            break
                        k = futs[fut]
                        try:
                            status_text, emails = fut.result()
                        except Exception:
                            status_text, emails = "ERROR", []
                        if not emails and email_scraper.is_rate_limited(status_text):
                            deferred.append(k)
                            continue
                        for r in key_to_rows[k]:
                            if emails:
                                # keep only the best N emails for this domain
                                for em in emails[:MAX_EMAILS_PER_DOMAIN]:
                                    nr = dict(r)
                                    nr[ecol] = em
                                    nr["scrape_status"] = "found"
                                    writer.writerow(nr)
                                    added += 1
                            else:
                                nr = dict(r)
                                nr["scrape_status"] = "not_found"
                                writer.writerow(nr)
                                empty += 1
                        if emails:
                            found += 1
                        out_f.flush()
                        ckpt.write(k + "\n")
                        ckpt.flush()
                        done += 1
                        if done % 10 == 0 or done == total:
                            emit("running", done, total, found, added, empty)
                finally:
                    # cancel any not-yet-started crawls on stop
                    for fut in futs:
                        fut.cancel()
            return deferred

        deferred = crawl_round(remaining)

        # ---- retry rounds for the sites that told us to slow down -------- #
        # Waiting is the whole point here: the cooldown the throttle is holding
        # for that platform is exactly how long those sites need. Racing back in
        # after ten seconds would just earn another 429 and a longer ban.
        round_no = 0
        while deferred and not stopped and round_no < max(0, int(retry_rounds)):
            round_no += 1
            extra["retry_round"] = round_no
            extra["rate_limited"] = len(deferred)
            pause = _cooldown_hint(retry_cooldown, round_no)
            extra["resume_at"] = time.time() + pause
            log(f"   {len(deferred)} site(s) rate-limited - waiting "
                f"{pause / 60:.1f} min, then retry {round_no}/{int(retry_rounds)}")
            emit("cooling_down", done, total, found, added, empty)
            if not _wait_out(pause, _stopping):
                stopped = True
                break
            extra["resume_at"] = 0
            emit("running", done, total, found, added, empty)
            deferred = crawl_round(deferred)

        extra["rate_limited"] = len(deferred)
        extra["resume_at"] = 0

    ckpt.close()

    if stopped:
        state = "stopped"
    elif deferred:
        # Not done, and not broken: some sites are still behind a rate limit.
        # The checkpoint and the partial output are deliberately LEFT on disk,
        # so the next run crawls these and only these.
        state = "rate_limited"
        log(f"   {len(deferred)} site(s) still rate-limited - left for the next "
            f"run (nothing is lost; they are NOT in the output as 'no email')")
    else:
        state = "done"
    summary = emit(state, done, total, found, added, empty)
    summary["rate_limited"] = len(deferred)

    # After a COMPLETE crawl, re-check found emails into the final ready file.
    pf = None
    if state == "done" and prefilter:
        try:
            pf = prefilter_found(output_path, reject_roles=reject_roles,
                                 dedupe=dedupe)
            summary["extracted_ready"] = pf["extracted_ready"]
            summary["extracted_filtered"] = pf["extracted_filtered"]
        except Exception as e:
            if progress_cb:
                try:
                    progress_cb({"state": "prefilter_error", "error": str(e)})
                except Exception:
                    pass

    # The single deliverable: the validated ready file if we made one, else the
    # raw extracted CSV.
    final_path = pf["ready_path"] if pf is not None else output_path
    summary["final_file"] = final_path
    _write_json_atomic(status_path(output_path), summary)

    if state == "done" and single_file:
        # Collapse to ONE file, keeping the name the caller asked for. The
        # validated rows REPLACE the raw extract in place, so you end up with
        # exactly `output_path` and nothing else — no _extracted, no
        # _ready_for_reoon suffix stacked on top of an already-long name.
        if pf is not None and os.path.abspath(final_path) != os.path.abspath(output_path):
            try:
                os.replace(final_path, output_path)
                final_path = output_path
                summary["final_file"] = final_path
            except OSError:
                pass                        # keep both rather than lose either
        for p in (stop_path(output_path), checkpoint_path(output_path),
                  status_path(output_path), done_path(output_path)):
            try:
                os.remove(p)
            except OSError:
                pass
    elif state == "done":
        # Legacy layout: keep sidecars + drop a DONE.txt summary.
        try:
            with open(done_path(output_path), "w", encoding="utf-8") as f:
                f.write(f"Email extraction complete.\n"
                        f"Input : {input_path}\n"
                        f"Output: {output_path}\n"
                        f"Sites crawled : {total}\n"
                        f"With emails    : {found}\n"
                        f"Email rows     : {added}\n"
                        f"Still empty     : {empty}\n")
                if pf is not None:
                    f.write(f"\nPre-filter of found emails:\n"
                            f"Ready for Reoon : {pf['extracted_ready']}\n"
                            f"Filtered out    : {pf['extracted_filtered']}\n"
                            f"Ready file      : {pf['ready_path']}\n")
        except Exception:
            pass
        for p in (stop_path(output_path), checkpoint_path(output_path)):
            try:
                os.remove(p)
            except OSError:
                pass

    # Record the outcome in the registry. This has to happen even though the
    # status file was just deleted above — otherwise a finished job would look
    # "unknown" and --resume-unfinished would start it all over again.
    mark_job_finished(output_path, state)
    return summary


# --------------------------------------------------------------------------- #
# Batch: process a whole folder (or a list) of CSVs — one file at a time
# --------------------------------------------------------------------------- #

BATCH_STATUS_NAME = "_batch_status.json"
BATCH_STOP_NAME = "_batch.STOP"


def batch_status_path(output_dir: str) -> str:
    return os.path.join(output_dir, BATCH_STATUS_NAME)


def batch_stop_path(output_dir: str) -> str:
    return os.path.join(output_dir, BATCH_STOP_NAME)


def read_batch_status(output_dir: str):
    try:
        with open(batch_status_path(output_dir), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def find_input_csvs(folder: str) -> list:
    """Top-level *.csv in `folder` (NO recursion), excluding files we generate.
    Sorted for stable order.

    The exclusion matters because a batch can now write its results into the
    same folder it read from — without it, a second run would try to extract
    emails from its own output."""
    out = []
    base = os.path.splitext(EXTRACTED_READY_NAME)[0].lower()
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in sorted(names):
        low = name.lower()
        if not low.endswith(".csv"):
            continue
        if low.startswith(base):                          # our own output
            continue
        if low.endswith("_extracted.csv") or low.endswith("_ready_for_reoon.csv"):
            continue                                      # older naming
        full = os.path.join(folder, name)
        if os.path.isfile(full):                 # top level only, not subdirs
            out.append(full)
    return out


def batch_output_name(input_file: str) -> str:
    """The single file one input of a BATCH leaves behind.

    A batch has many inputs, so the names have to differ — the trailing number
    of the input is used when there is one, which is the normal case:

        active_no_email_003.csv -> Extracted_Emails_Ready_For_Reoon_003.csv
        my_leads.csv            -> Extracted_Emails_Ready_For_Reoon_my_leads.csv

    (Single-file runs just use EXTRACTED_READY_NAME, with no tag at all.)
    """
    stem = os.path.splitext(os.path.basename(input_file))[0]
    match = re.search(r"(\d+)$", stem)
    tag = match.group(1) if match else re.sub(r"[^A-Za-z0-9]+", "_", stem).strip("_")
    base = os.path.splitext(EXTRACTED_READY_NAME)[0]
    return f"{base}_{tag}.csv" if tag else EXTRACTED_READY_NAME


def _final_for(input_file: str, output_dir: str, prefilter: bool) -> tuple:
    """(output_path, final_path) for one input file inside output_dir.

    Both are the SAME path: the validated rows replace the raw extract in
    place, so each input leaves exactly one file behind and nothing else."""
    path = os.path.join(output_dir, batch_output_name(input_file))
    return path, path


def run_extraction_files(files, output_dir, *, url_col="website",
                         email_col="emails", workers=DEFAULT_WORKERS, pages=3,
                         only_missing=True, prefilter=True, reject_roles=None,
                         dedupe=True, google_fallback=False,
                         retry_rounds=DEFAULT_RETRY_ROUNDS,
                         retry_cooldown=DEFAULT_RETRY_COOLDOWN,
                         host_interval=None, max_rps=None, redo=False,
                         progress_cb=None, should_stop=None, log=print) -> dict:
    """Extract emails for each CSV in `files`, ONE AT A TIME, into output_dir.

    Resumable: a file that FINISHED is skipped, so re-running after a crash or a
    stop continues where it left off. "Finished" means its output exists and its
    checkpoint is gone — a file left half-crawled, or one holding sites that are
    still rate-limited, keeps its checkpoint and is therefore picked up again
    and continued, crawling only the sites it never got an answer for.

    `redo` crawls every file again from scratch, ignoring what is already
    there. It exists for one situation: a campaign extracted while the IP was
    being rate-limited. Those runs recorded a blocked site as a site with no
    address and checkpointed it, so the output LOOKS finished and the sites are
    lost inside it. Re-running with redo=True is the only way to get them back.

    Stop cleanly by creating `_batch.STOP` in output_dir (or via should_stop) —
    it finishes the row in flight, between/within files.
    """
    output_dir = os.path.abspath(output_dir)
    os.makedirs(output_dir, exist_ok=True)
    total = len(files)

    def batch_stopped():
        return bool(should_stop and should_stop()) or \
            os.path.exists(batch_stop_path(output_dir))

    limited = []                      # files with sites still rate-limited

    def emit(state, idx, current, done, skipped, errors):
        data = {"state": state, "output_dir": output_dir, "files_total": total,
                "files_index": idx, "current_file": current, "files_done": done,
                "files_skipped": skipped, "files_errored": errors,
                "files_rate_limited": len(limited),
                "pid": os.getpid(), "updated_at": time.time()}
        _write_json_atomic(batch_status_path(output_dir), data)
        if progress_cb:
            try:
                progress_cb(data)
            except Exception:
                pass
        return data

    done = skipped = errors = 0
    per_file = []
    log(f"Batch: {total} file(s) -> {output_dir}")
    emit("running", 0, "", done, skipped, errors)

    for idx, f in enumerate(files, start=1):
        if batch_stopped():
            log("Batch stopped.")
            emit("stopped", idx - 1, "", done, skipped, errors)
            return {"state": "stopped", "files_total": total, "files_done": done,
                    "files_skipped": skipped, "files_errored": errors,
                    "output_dir": output_dir, "per_file": per_file}

        name = os.path.basename(f)
        out_path, final = _final_for(f, output_dir, prefilter)
        # A leftover checkpoint means the file is NOT finished — it was cut
        # short, or it is holding sites that were rate-limited. Skipping it on
        # the strength of the output file alone is how those sites used to be
        # lost for good.
        unfinished = os.path.exists(checkpoint_path(out_path))
        if os.path.exists(final) and not unfinished and not redo:
            skipped += 1
            log(f"[{idx}/{total}] skip (already done): {name}")
            emit("running", idx, name, done, skipped, errors)
            continue

        log(f"[{idx}/{total}] "
            f"{'re-crawling' if redo else 'continuing' if unfinished else 'extracting'}"
            f": {name}")
        emit("running", idx, name, done, skipped, errors)
        try:
            summary = run_extraction(
                f, out_path, url_col=url_col, email_col=email_col,
                workers=workers, pages=pages, only_missing=only_missing,
                resume=not redo, prefilter=prefilter, reject_roles=reject_roles,
                dedupe=dedupe, google_fallback=google_fallback,
                retry_rounds=retry_rounds, retry_cooldown=retry_cooldown,
                host_interval=host_interval, max_rps=max_rps,
                single_file=True, should_stop=batch_stopped, log=log,
                # Forward the per-file status too, so a watcher sees "waiting
                # out a rate limit" rather than an unexplained stall. The two
                # shapes are told apart by the "files_total" key.
                progress_cb=progress_cb)
        except Exception as e:
            errors += 1
            log(f"[{idx}/{total}] ERROR {name}: {type(e).__name__}: {e}")
            per_file.append({"file": f, "error": str(e)})
            emit("running", idx, name, done, skipped, errors)
            continue

        if summary.get("state") == "stopped":
            log("Batch stopped mid-file (will resume this file next run).")
            emit("stopped", idx, name, done, skipped, errors)
            return {"state": "stopped", "files_total": total, "files_done": done,
                    "files_skipped": skipped, "files_errored": errors,
                    "files_rate_limited": len(limited),
                    "output_dir": output_dir, "per_file": per_file}

        if summary.get("state") == "rate_limited":
            # Carry on with the next file rather than sitting here: the other
            # files are full of domains on OTHER platforms, which are not
            # rate-limiting us at all. This one keeps its checkpoint and is
            # continued on the next pass.
            limited.append(f)
            per_file.append({"file": f, "final": summary.get("final_file"),
                             "emails": summary.get("emails_added", 0),
                             "rate_limited": summary.get("rate_limited", 0)})
            log(f"[{idx}/{total}] {summary.get('rate_limited', 0)} site(s) still "
                f"rate-limited in {name} - moving on, it will be continued")
            emit("running", idx, name, done, skipped, errors)
            continue

        done += 1
        per_file.append({"file": f, "final": summary.get("final_file"),
                         "emails": summary.get("extracted_ready",
                                               summary.get("emails_added", 0))})
        log(f"[{idx}/{total}] done: {name} -> "
            f"{os.path.basename(summary.get('final_file', ''))}")
        emit("running", idx, name, done, skipped, errors)

    # finished cleanly — drop the stop marker if any, keep the status file
    try:
        os.remove(batch_stop_path(output_dir))
    except OSError:
        pass
    state = "rate_limited" if limited else "done"
    log(f"\nBatch complete. Extracted {done}, skipped {skipped} already-done, "
        f"{errors} error(s), {total} total.")
    if limited:
        log(f"{len(limited)} file(s) still hold rate-limited sites. Run this "
            f"folder again later and only those sites are crawled.")
    summary = emit(state, total, "", done, skipped, errors) | {
        "state": state, "per_file": per_file,
        "files_rate_limited": len(limited),
        "rate_limited_files": list(limited)}
    mark_job_finished(output_dir, state)
    if state == "done":
        # Clear the bookkeeping files: the output folder is a deliverable
        # folder, and a finished batch should leave only its results. A batch
        # with rate-limited leftovers is NOT finished, so its status file stays.
        for p in (batch_status_path(output_dir), batch_stop_path(output_dir)):
            try:
                os.remove(p)
            except OSError:
                pass
    return summary


def run_extraction_folder(folder, *, output_dir=None, **kwargs) -> dict:
    """Extract emails for every TOP-LEVEL CSV in `folder`, one file at a time.

    Outputs go to `output_dir` (default: <folder>/Extracted_Emails). Subfolders
    are ignored. See run_extraction_files for resume/stop behaviour.
    """
    folder = os.path.abspath(folder)
    if output_dir is None:
        output_dir = os.path.join(folder, "Extracted_Emails")
    files = find_input_csvs(folder)
    log = kwargs.get("log", print)
    log(f"Found {len(files)} top-level CSV file(s) in:\n  {folder}")
    return run_extraction_files(files, output_dir, **kwargs)
