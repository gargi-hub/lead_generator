#!/usr/bin/env python3
"""
Headless email-extraction worker — no GUI.

This is what runs "in the background". The GUI (or you) launches it detached so
it keeps going even if the launching window is closed:

    pythonw email_extract_worker.py input.csv output.csv --workers 20 --pages 3

It writes results incrementally and maintains <output>.status.json the whole
time (see email_extract_core). When finished it drops <output>.DONE.txt and, on
Windows, beeps + shows a small "done" popup (suppress with --no-popup).

Stop a running job by creating the file <output>.STOP (the GUI's Stop button
does exactly this); the worker finishes the site in flight and exits cleanly.

RESTARTING AN INTERRUPTED RUN
-----------------------------
If the machine is shut down (or the process is killed) mid-run, nothing is
lost — the output CSV and the .checkpoint are written as it goes. Restart
everything that never finished with:

    python email_extract_worker.py --resume-unfinished

Each job resumes from its own checkpoint, so no site is crawled twice. The GUI
has a button for this, and can register it to run automatically at logon.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autostart
import email_extract_core as core


# --------------------------------------------------------------------------- #
# Auto-resume after a Windows restart
# --------------------------------------------------------------------------- #
# A shortcut in the user's Startup folder, nothing more — see autostart.py,
# which the unattended runner uses for the same purpose.

_HERE = os.path.dirname(os.path.abspath(__file__))
AUTOSTART_TASK = "EmailExtractor_ResumeUnfinished"


def autostart_path() -> str:
    return autostart.path_for(AUTOSTART_TASK)


def autostart_enabled() -> bool:
    return autostart.enabled(AUTOSTART_TASK)


def autostart_enable() -> str:
    return autostart.enable(AUTOSTART_TASK, os.path.basename(__file__),
                            ["--resume-unfinished"])


def autostart_disable() -> None:
    autostart.disable(AUTOSTART_TASK)


def relaunch_unfinished(detached=True, log=print) -> int:
    """Restart every registered job that never finished. Returns how many.

    Each job stored the argv that started it, so this simply re-issues that
    command; run_extraction then skips the sites already in the checkpoint.
    """
    jobs = core.unfinished_jobs()
    if not jobs:
        log("No unfinished jobs.")
        return 0

    flags = 0
    if os.name == "nt" and detached:
        flags = 0x00000008 | 0x00000200   # DETACHED_PROCESS | NEW_PROCESS_GROUP

    started = 0
    for job in jobs:
        cmd = list(job.get("cmd") or [])
        if not cmd:
            continue
        # Never start over: force a resume even if the original command said
        # --no-resume (that flag was about the FIRST launch, not this restart).
        cmd = [a for a in cmd if a != "--no-resume"]
        try:
            subprocess.Popen(cmd, cwd=os.path.dirname(os.path.abspath(__file__)),
                             close_fds=True, creationflags=flags)
            started += 1
            log(f"resumed: {os.path.basename(job.get('output', ''))}")
        except Exception as e:
            log(f"could not resume {job.get('output', '')}: {e}")
    return started


def notify_done(title: str, message: str) -> None:
    """Best-effort desktop notification (Windows). Never raises."""
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass
    try:
        import ctypes
        # MB_ICONINFORMATION | MB_SYSTEMMODAL -> comes to the foreground
        ctypes.windll.user32.MessageBoxW(0, message, title, 0x40 | 0x1000)
    except Exception:
        pass


def main() -> int:
    p = argparse.ArgumentParser(description="Headless email-extraction worker.")
    p.add_argument("input", nargs="?", help="Input CSV (single-file mode).")
    p.add_argument("output", nargs="?",
                   help="Output CSV (single-file mode; sidecars sit beside it).")
    p.add_argument("--folder", help="Batch mode: extract every TOP-LEVEL CSV in "
                                    "this folder, one file at a time (resumable).")
    p.add_argument("--output-dir", help="Where batch outputs go "
                                        "(default: <folder>/Extracted_Emails).")
    p.add_argument("--url-col", default="website")
    p.add_argument("--email-col", default="emails")
    p.add_argument("--workers", type=int, default=20)
    p.add_argument("--pages", type=int, default=3,
                   help="Max downloads per site (homepage + contact pages).")
    p.add_argument("--all", dest="only_missing", action="store_false",
                   help="Crawl every row, not just rows with a missing email.")
    p.add_argument("--no-resume", dest="resume", action="store_false",
                   help="Start fresh instead of resuming from a checkpoint.")
    p.add_argument("--no-popup", dest="popup", action="store_false",
                   help="Do not show the completion popup / beep.")
    p.add_argument("--no-prefilter", dest="prefilter", action="store_false",
                   help="Do NOT re-check found emails into <name>_ready_for_reoon.csv.")
    p.add_argument("--keep-roles", dest="reject_roles", action="store_false",
                   help="Keep role addresses (noreply@, …) when pre-filtering.")
    p.add_argument("--no-dedupe", dest="dedupe", action="store_false",
                   help="Keep duplicate emails when pre-filtering.")
    p.add_argument("--google", dest="google_fallback", action="store_true",
                   help="Also try a Google search for sites with no email "
                        "(slow; Google blocks it quickly — small batches only).")
    p.add_argument("--resume-unfinished", action="store_true",
                   help="Restart every registered job that never finished "
                        "(after a reboot/crash) and exit. Each one continues "
                        "from its checkpoint.")
    p.add_argument("--list-unfinished", action="store_true",
                   help="Print the jobs --resume-unfinished would restart.")
    p.add_argument("--install-autostart", action="store_true",
                   help="Resume unfinished jobs automatically at every Windows "
                        "logon, then exit.")
    p.add_argument("--remove-autostart", action="store_true",
                   help="Undo --install-autostart, then exit.")
    args = p.parse_args()

    if args.install_autostart:
        print(f"auto-resume installed: {autostart_enable()}")
        return 0
    if args.remove_autostart:
        autostart_disable()
        print("auto-resume removed.")
        return 0

    # ---- restart-after-interruption modes (no crawling here) ------------ #
    if args.list_unfinished:
        jobs = core.unfinished_jobs()
        if not jobs:
            print("No unfinished jobs.")
        for j in jobs:
            st = core.job_state(j)
            print(f"{st:>8}  {j.get('output')}")
        return 0

    if args.resume_unfinished:
        # Console output is wanted here: this runs from a button, a shell, or
        # the logon task, and reports what it restarted.
        return 0 if relaunch_unfinished() >= 0 else 1

    # The deep engine prints verbosely per page/thread. This worker runs detached
    # (no console), so silence stdout to avoid overhead; errors still go to the
    # status.json. Keep stderr for genuine crashes.
    try:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        pass

    reject_roles = (core.email_verifier.load_reject_roles()
                    if args.reject_roles else None)

    if not core.email_scraper.available():
        if args.popup:
            notify_done("Email Extractor — error",
                        "The email_extractor crawler could not be found.\n"
                        "Set the EMAIL_EXTRACTOR_DIR environment variable.")
        return 2

    # ---- Batch (folder) mode ------------------------------------------- #
    if args.folder:
        out_dir = args.output_dir or os.path.join(args.folder, "Extracted_Emails")
        try:
            summary = core.run_extraction_folder(
                args.folder, output_dir=out_dir,
                url_col=args.url_col, email_col=args.email_col,
                workers=args.workers, pages=args.pages,
                only_missing=args.only_missing, prefilter=args.prefilter,
                reject_roles=reject_roles, dedupe=args.dedupe,
                google_fallback=args.google_fallback)
        except Exception:
            err = traceback.format_exc()
            if args.popup:
                notify_done("Email Extractor — batch error",
                            f"Folder extraction failed:\n{args.folder}\n\n"
                            f"{err.splitlines()[-1] if err else ''}")
            return 1
        if args.popup:
            state = summary.get("state")
            limited = summary.get("files_rate_limited", 0)
            head = {"stopped": "stopped",
                    "rate_limited": "rate-limited"}.get(state, "done")
            notify_done(f"Email Extractor — batch {head}",
                        f"Folder: {os.path.basename(args.folder.rstrip('/\\'))}\n\n"
                        f"Files total   : {summary.get('files_total', 0)}\n"
                        f"Extracted     : {summary.get('files_done', 0)}\n"
                        f"Already done  : {summary.get('files_skipped', 0)}\n"
                        f"Errors        : {summary.get('files_errored', 0)}\n"
                        + (f"Rate-limited  : {limited} file(s) — run the folder "
                           f"again later and\n                only the blocked "
                           f"sites are crawled.\n" if limited else "")
                        + f"\nOutput: {summary.get('output_dir', out_dir)}")
        return 0

    # ---- Single-file mode ---------------------------------------------- #
    if not args.input or not args.output:
        sys.stderr.write("Provide input+output CSV, or --folder for batch mode.\n")
        return 2
    try:
        summary = core.run_extraction(
            args.input, args.output,
            url_col=args.url_col, email_col=args.email_col,
            workers=args.workers, pages=args.pages,
            only_missing=args.only_missing, resume=args.resume,
            prefilter=args.prefilter, reject_roles=reject_roles,
            dedupe=args.dedupe, google_fallback=args.google_fallback)
    except Exception:
        err = traceback.format_exc()
        try:
            core._write_json_atomic(core.status_path(args.output), {
                "state": "error", "error": err,
                "input": args.input, "output": args.output})
        except Exception:
            pass
        if args.popup:
            notify_done("Email Extractor — error",
                        f"Extraction failed for:\n{args.input}\n\n"
                        f"{err.splitlines()[-1] if err else ''}")
        return 1

    if args.popup:
        if summary.get("state") == "stopped":
            notify_done("Email Extractor — stopped",
                        f"Stopped: {os.path.basename(args.output)}\n"
                        f"{summary.get('done', 0)}/{summary.get('total', 0)} "
                        f"sites done before stop.")
        else:
            final = summary.get("final_file", args.output)
            extra = ""
            if "extracted_ready" in summary:
                extra = (f"\nFinal emails    : {summary.get('extracted_ready', 0)} "
                         f"(max 5 per domain)"
                         f"\nFiltered out    : {summary.get('extracted_filtered', 0)}")
            notify_done("Email Extractor — done",
                        f"Finished: {os.path.basename(final)}\n\n"
                        f"Sites crawled : {summary.get('total', 0)}\n"
                        f"With emails    : {summary.get('found', 0)}\n"
                        f"Email rows     : {summary.get('emails_added', 0)}\n"
                        f"Still empty     : {summary.get('still_empty', 0)}"
                        + extra)
    return 0


if __name__ == "__main__":
    sys.exit(main())
