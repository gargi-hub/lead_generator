#!/usr/bin/env python3
"""
Email Extractor — SEPARATE, standalone tool (not part of the main pipeline).

The main pipeline (verifier_gui.py) deliberately does NOT crawl websites, because
crawling is slow and would stall the run. Instead it drops rows with no email into
`*_no_email_*.csv` files. Run THIS tool on those files (or any CSV) whenever you
like — it crawls each site to try to find an email.

Two ways to run:
  • Run here          — crawl in this window; you watch it live (closing the
                        window stops it).
  • Run in background — launch a detached worker that keeps running even if you
                        close this window. It writes results incrementally and
                        pops a "done" notification when finished. Reopen this
                        tool any time to see live status of background jobs.

Uses the crawler in ../email_extractor via the email_scraper.py adapter, and the
shared logic in email_extract_core.py (same as the background worker).

Run:  python email_extractor_gui.py
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import email_scraper
import email_extract_core as core
import email_extract_worker as worker
import pipeline_layout as layout

DEFAULT_WORKERS = 20
DEFAULT_PAGES = 3       # fast mode: homepage + up to 2 contact pages
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
WORKER_SCRIPT = os.path.join(_THIS_DIR, "email_extract_worker.py")
# The job registry lives in email_extract_core (core.JOBS_FILE) so the headless
# worker and this window read and write the same list.

# NO folder is created for extraction results. The addresses it finds are
# Reoon-ready, so when the input comes from a campaign they go straight into
# that campaign's 02_Active_Ready_For_Reoon, under one obvious name:
#   <campaign>/02_Active_Ready_For_Reoon/Extracted_Emails_Ready_For_Reoon.csv
# For a loose CSV anywhere else, the result is written beside it.
# (All names come from pipeline_layout.py — the one place they are defined.)
READY_FILENAME = layout.EXTRACTED_READY_FILENAME

# Folders inside a campaign whose CSVs are extraction INPUTS.
CAMPAIGN_INPUT_DIRS = (layout.DIR_NO_EMAIL, layout.DIR_CLEANED)


def campaign_output_dir(input_dir: str) -> str:
    """Where results for files in `input_dir` belong.

    Inside a campaign -> that campaign's 02_Active_Ready_For_Reoon. Anywhere
    else -> the folder the input is already in. Either way: no new folder."""
    input_dir = os.path.abspath(input_dir)
    if os.path.basename(input_dir) in CAMPAIGN_INPUT_DIRS:
        return os.path.join(os.path.dirname(input_dir), layout.DIR_ACTIVE_READY)
    return input_dir


def default_output_for(input_path: str) -> str:
    """The single file a run on `input_path` will leave behind."""
    d = campaign_output_dir(os.path.dirname(os.path.abspath(input_path)))
    return os.path.join(d, READY_FILENAME)


class ExtractorApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Email Extractor (standalone)")
        self.geometry("880x760")
        self.minsize(760, 660)

        self.q: queue.Queue = queue.Queue()
        self.busy = False

        self.input_file = tk.StringVar()
        self.output_file = tk.StringVar()
        self.batch_folder = tk.StringVar()
        self.url_col = tk.StringVar(value="website")
        self.email_col = tk.StringVar(value="emails")
        self.workers = tk.IntVar(value=DEFAULT_WORKERS)
        self.pages = tk.IntVar(value=DEFAULT_PAGES)
        self.only_missing = tk.BooleanVar(value=True)
        self.prefilter = tk.BooleanVar(value=True)
        self.google_fallback = tk.BooleanVar(value=False)
        # Restart-after-interruption. The checkbox reflects what is actually
        # installed in the Startup folder, not a remembered preference.
        self.autostart = tk.BooleanVar(value=worker.autostart_enabled())
        self.unfinished_info = tk.StringVar(value="")

        self._build_ui()
        self._refresh_jobs()
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        ttk.Label(self, text="Email Extractor", font=("Segoe UI", 15, "bold")).pack(
            anchor="w", padx=16, pady=(14, 0))
        ttk.Label(self, text="Crawl the websites of rows with no email and fill in "
                             "any address found. Standalone — runs independently of "
                             "the main pipeline.", foreground="#555",
                  wraplength=820, justify="left").pack(anchor="w", padx=16, pady=(0, 8))

        if not email_scraper.available():
            ttk.Label(self, text="⚠  email_extractor crawler not found. Set the "
                                 "EMAIL_EXTRACTOR_DIR environment variable to its path.",
                      foreground="#a00", wraplength=820, justify="left").pack(
                anchor="w", padx=16, pady=(0, 6))

        f = ttk.Frame(self)
        f.pack(fill="x", padx=16, pady=4)
        f.columnconfigure(1, weight=1)

        r = 0
        ttk.Label(f, text="Input CSV:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.input_file, width=64).grid(row=r, column=1, sticky="we")
        ttk.Button(f, text="Browse…", command=self._pick_input).grid(row=r, column=2, padx=4)
        r += 1
        ttk.Label(f, text="Output CSV:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.output_file, width=64).grid(row=r, column=1, sticky="we")
        ttk.Button(f, text="Browse…", command=self._pick_output).grid(row=r, column=2, padx=4)
        r += 1
        ttk.Label(f, text="URL column:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.url_col, width=20).grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(f, text="Email column:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.email_col, width=20).grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(f, text="Parallel workers:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Spinbox(f, from_=1, to=100, increment=1, width=10,
                    textvariable=self.workers).grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(f, text="Pages per site:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Spinbox(f, from_=1, to=200, increment=1, width=10,
                    textvariable=self.pages).grid(row=r, column=1, sticky="w")
        ttk.Label(f, text="(homepage + contact page only — it stops as soon as an "
                          "email is found; 3 is plenty)",
                  foreground="#777").grid(row=r, column=2, sticky="w", padx=6)
        r += 1
        ttk.Checkbutton(f, text="Only crawl rows with a missing email "
                               "(uncheck to crawl every row)",
                        variable=self.only_missing).grid(row=r, column=1,
                        columnspan=2, sticky="w", pady=(6, 2))
        r += 1
        ttk.Checkbutton(f, text="After crawling, write a final "
                               "'_ready_for_reoon.csv' (role/dupe/syntax checked)",
                        variable=self.prefilter).grid(row=r, column=1,
                        columnspan=2, sticky="w", pady=(0, 2))
        r += 1
        ttk.Checkbutton(f, text="Also try Google search for sites with no email "
                               "(slow; Google blocks it after a few hundred queries "
                               "— use only for small batches)",
                        variable=self.google_fallback).grid(row=r, column=1,
                        columnspan=2, sticky="w", pady=(0, 2))
        r += 1
        btns = ttk.Frame(f)
        btns.grid(row=r, column=1, columnspan=2, sticky="w", pady=10)
        self.btn_fg = ttk.Button(btns, text="▶  Run here", command=self._run_foreground)
        self.btn_fg.pack(side="left")
        self.btn_bg = ttk.Button(btns, text="🚀  Run in background",
                                 command=self._run_background)
        self.btn_bg.pack(side="left", padx=8)
        self.btn_merge = ttk.Button(btns, text="🔗  Merge extracted → one file",
                                    command=self._merge_extracted)
        self.btn_merge.pack(side="left")

        # ---- batch: whole folder ----------------------------------------- #
        batch = ttk.LabelFrame(self, text="Or: extract a WHOLE FOLDER  (all "
                               "top-level CSVs, one file at a time, resumable)")
        batch.pack(fill="x", padx=16, pady=(2, 4))
        bf = ttk.Frame(batch)
        bf.pack(fill="x", padx=6, pady=6)
        bf.columnconfigure(1, weight=1)
        ttk.Label(bf, text="Folder:").grid(row=0, column=0, sticky="w")
        ttk.Entry(bf, textvariable=self.batch_folder).grid(row=0, column=1, sticky="we", padx=4)
        ttk.Button(bf, text="Choose folder…", command=self._pick_batch_folder).grid(
            row=0, column=2, padx=2)
        bb = ttk.Frame(batch)
        bb.pack(fill="x", padx=6, pady=(0, 6))
        self.btn_folder_fg = ttk.Button(bb, text="▶  Run folder here",
                                        command=self._run_folder_foreground)
        self.btn_folder_fg.pack(side="left")
        self.btn_folder_bg = ttk.Button(bb, text="🚀  Run folder in background",
                                        command=self._run_folder_background)
        self.btn_folder_bg.pack(side="left", padx=8)
        self.btn_folder_stop = ttk.Button(bb, text="Stop folder",
                                          command=self._stop_batch_folder)
        self.btn_folder_stop.pack(side="left")
        ttk.Label(bb, text="Results go to the campaign's "
                           f"{layout.DIR_ACTIVE_READY} (or beside the inputs). "
                           "Re-run to resume — finished files are skipped. "
                           "Subfolders ignored.",
                  foreground="#777").pack(side="left", padx=10)

        # ---- background jobs panel --------------------------------------- #
        jobs = ttk.LabelFrame(self, text="Background jobs (keep running if you "
                                         "close this window; anything cut short "
                                         "can be resumed below)")
        jobs.pack(fill="x", padx=16, pady=(6, 4))
        cols = ("file", "state", "progress", "found", "updated")
        self.tree = ttk.Treeview(jobs, columns=cols, show="headings", height=5)
        for c, w, txt in (("file", 300, "Output file"), ("state", 80, "State"),
                          ("progress", 120, "Progress"), ("found", 80, "Found"),
                          ("updated", 90, "Updated")):
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(side="left", fill="x", expand=True, padx=(4, 0), pady=4)
        jb = ttk.Frame(jobs)
        jb.pack(side="right", fill="y", padx=4, pady=4)
        ttk.Button(jb, text="Refresh", command=self._refresh_jobs).pack(fill="x", pady=1)
        ttk.Button(jb, text="Stop", command=self._stop_selected).pack(fill="x", pady=1)
        ttk.Button(jb, text="Open folder", command=self._open_selected).pack(fill="x", pady=1)
        ttk.Button(jb, text="Remove", command=self._remove_selected).pack(fill="x", pady=1)

        # ---- restart what did not finish --------------------------------- #
        res = ttk.Frame(jobs)
        res.pack(side="bottom", fill="x", padx=6, pady=(0, 6))
        self.btn_resume = ttk.Button(res, text="↻  Resume unfinished jobs",
                                     command=self._resume_unfinished)
        self.btn_resume.pack(side="left")
        ttk.Checkbutton(res, text="Resume automatically after a Windows restart",
                        variable=self.autostart,
                        command=self._toggle_autostart).pack(side="left", padx=10)
        ttk.Label(res, textvariable=self.unfinished_info,
                  foreground="#a05a00").pack(side="left", padx=6)

        # ---- log + progress ---------------------------------------------- #
        bottom = ttk.LabelFrame(self, text="Progress log")
        bottom.pack(fill="both", expand=True, padx=16, pady=(6, 4))
        self.logbox = tk.Text(bottom, height=10, wrap="word", state="disabled",
                              font=("Consolas", 9), background="#101418",
                              foreground="#d6dde6")
        scroll = ttk.Scrollbar(bottom, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=scroll.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", padx=16, pady=(0, 2))
        self.statusline = ttk.Label(self, text="Ready.", foreground="#333")
        self.statusline.pack(anchor="w", padx=16, pady=(0, 10))

    # --------------------------------------------------------------- pickers
    def _pick_input(self):
        path = filedialog.askopenfilename(
            title="Select input CSV", filetypes=[("CSV files", "*.csv"), ("All", "*.*")])
        if path:
            self.input_file.set(path)
            if not self.output_file.get():
                self.output_file.set(default_output_for(path))

    def _pick_output(self):
        path = filedialog.asksaveasfilename(
            title="Save output CSV", defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")])
        if path:
            self.output_file.set(path)

    # -------------------------------------------------------- batch (folder)
    def _pick_batch_folder(self):
        d = filedialog.askdirectory(title="Choose a folder of CSVs to extract")
        if d:
            self.batch_folder.set(d)

    def _batch_output_dir(self, folder):
        """Same rule as a single file: into the campaign's 02 folder when the
        input came from one, otherwise straight back into the input folder.
        No folder is created. Our own results are skipped on a re-run (see
        core.find_input_csvs), so writing beside the inputs is safe."""
        return campaign_output_dir(folder)

    def _folder_common_kw(self):
        return dict(url_col=self.url_col.get().strip() or "website",
                    email_col=self.email_col.get().strip() or "emails",
                    workers=max(1, self.workers.get()),
                    pages=max(1, self.pages.get()),
                    only_missing=self.only_missing.get(),
                    prefilter=self.prefilter.get(),
                    google_fallback=self.google_fallback.get())

    def _validate_folder(self):
        folder = self.batch_folder.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showwarning("Pick a folder", "Choose a valid folder.")
            return None
        if not email_scraper.available():
            messagebox.showerror("Crawler not found",
                                 "email_extractor could not be found. Set the "
                                 "EMAIL_EXTRACTOR_DIR environment variable.")
            return None
        files = core.find_input_csvs(folder)
        if not files:
            messagebox.showinfo("No CSVs",
                                "No top-level CSV files found in that folder "
                                "(subfolders are ignored).")
            return None
        return folder, files

    def _run_folder_foreground(self):
        if self.busy:
            return
        v = self._validate_folder()
        if not v:
            return
        folder, files = v
        out_dir = self._batch_output_dir(folder)
        if not messagebox.askyesno(
                "Run folder", f"{len(files)} top-level CSV file(s) found.\n\n"
                f"Outputs -> {out_dir}\n\nRuns one file at a time; already-"
                "finished files are skipped (resume). Start now?"):
            return
        try:
            os.remove(core.batch_stop_path(out_dir))
        except OSError:
            pass
        self.busy = True
        for b in (self.btn_fg, self.btn_bg, self.btn_merge,
                  self.btn_folder_fg, self.btn_folder_bg):
            b.configure(state="disabled")
        self.set_status("Batch starting…")
        self.log("=" * 60)
        self.log(f"[folder] {folder} -> {out_dir}  ({len(files)} files)")
        kw = dict(self._folder_common_kw(),
                  reject_roles=core.email_verifier.load_reject_roles(), dedupe=True)

        def cb(data):
            if "files_total" in data:
                self.q.put(("progress", data.get("files_index", 0),
                            max(data.get("files_total", 1), 1)))
                self.set_status(f"[{data.get('files_index',0)}/"
                                f"{data.get('files_total',0)}] "
                                f"{data.get('current_file','')} — "
                                f"done {data.get('files_done',0)}, "
                                f"skipped {data.get('files_skipped',0)}")

        def wrapped():
            try:
                summary = core.run_extraction_folder(
                    folder, output_dir=out_dir, progress_cb=cb,
                    log=lambda m: self.q.put(("log", m)), **kw)
                self.q.put(("done", lambda: self._folder_done(out_dir, summary)))
            except Exception:
                self.q.put(("error", traceback.format_exc()))

        threading.Thread(target=wrapped, daemon=True).start()

    def _run_folder_background(self):
        v = self._validate_folder()
        if not v:
            return
        folder, files = v
        if not os.path.isfile(WORKER_SCRIPT):
            messagebox.showerror("Not found", f"Worker not found:\n{WORKER_SCRIPT}")
            return
        out_dir = self._batch_output_dir(folder)
        try:
            os.remove(core.batch_stop_path(out_dir))
        except OSError:
            pass
        exe = sys.executable
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(pyw):
            exe = pyw
        cmd = [exe, WORKER_SCRIPT, "--folder", folder, "--output-dir", out_dir,
               "--url-col", self.url_col.get().strip() or "website",
               "--email-col", self.email_col.get().strip() or "emails",
               "--workers", str(max(1, self.workers.get())),
               "--pages", str(max(1, self.pages.get()))]
        if not self.only_missing.get():
            cmd.append("--all")
        if not self.prefilter.get():
            cmd.append("--no-prefilter")
        if self.google_fallback.get():
            cmd.append("--google")
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
        try:
            subprocess.Popen(cmd, cwd=_THIS_DIR, close_fds=True, creationflags=flags)
        except Exception as e:
            messagebox.showerror("Launch failed", str(e))
            return
        self._register_job(folder, out_dir, cmd=cmd, kind="folder")
        self.log(f"[folder/background] {folder} -> {out_dir}  ({len(files)} files)")
        self.set_status("Folder batch launched in background. Close this window "
                        "any time; it keeps running. Re-run the folder to resume.")
        messagebox.showinfo("Batch launched",
                            f"{len(files)} file(s) will be processed one at a "
                            f"time.\n\nOutputs -> {out_dir}\n\nYou can close this "
                            "window; it keeps running and notifies you when done. "
                            "Re-run the same folder to resume after any break.")

    def _stop_batch_folder(self):
        folder = self.batch_folder.get().strip()
        if not folder:
            return
        out_dir = self._batch_output_dir(folder)
        try:
            os.makedirs(out_dir, exist_ok=True)
            open(core.batch_stop_path(out_dir), "w").close()
            self.set_status("Stop requested for the folder batch "
                            "(finishes the row in flight, then stops).")
        except Exception as e:
            messagebox.showerror("Stop failed", str(e))

    def _folder_done(self, out_dir, summary):
        for b in (self.btn_fg, self.btn_bg, self.btn_merge,
                  self.btn_folder_fg, self.btn_folder_bg):
            b.configure(state="normal")
        st = summary.get("state")
        limited = summary.get("files_rate_limited", 0)
        word = {"stopped": "stopped",
                "rate_limited": "paused by a rate limit"}.get(st, "complete")
        # Saying "complete" when sites are still blocked is how they get
        # forgotten — the files are unfinished and will be continued.
        extra = (f"\n{limited} file(s) still hold sites that answered "
                 f"'too many requests'.\nRun the folder again later and only "
                 f"those sites are crawled." if limited else "")
        self.set_status(f"Folder {word} — {summary.get('files_done',0)} extracted, "
                        f"{summary.get('files_skipped',0)} skipped, "
                        f"{summary.get('files_errored',0)} error(s)"
                        + (f", {limited} rate-limited." if limited else "."))
        if messagebox.askyesno("Folder done", f"Folder extraction {word}.\n\n"
                               f"Files total  : {summary.get('files_total',0)}\n"
                               f"Extracted    : {summary.get('files_done',0)}\n"
                               f"Already done : {summary.get('files_skipped',0)}\n"
                               f"Errors       : {summary.get('files_errored',0)}\n"
                               f"{extra}\n\n"
                               "Open the output folder?"):
            os.startfile(out_dir)

    # ---------------------------------------------------------- log / queue
    def log(self, msg):
        self.q.put(("log", msg))

    def set_status(self, msg):
        self.q.put(("status", msg))

    def _poll_queue(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "log":
                    self.logbox.configure(state="normal")
                    self.logbox.insert("end", item[1] + "\n")
                    self.logbox.see("end")
                    self.logbox.configure(state="disabled")
                elif kind == "status":
                    self.statusline.configure(text=item[1])
                elif kind == "progress":
                    self.progress.configure(maximum=max(item[2], 1), value=item[1])
                elif kind == "done":
                    self.busy = False
                    for b in (self.btn_fg, self.btn_bg, self.btn_merge,
                              self.btn_folder_fg, self.btn_folder_bg):
                        b.configure(state="normal")
                    item[1]()
                elif kind == "error":
                    self.busy = False
                    for b in (self.btn_fg, self.btn_bg, self.btn_merge,
                              self.btn_folder_fg, self.btn_folder_bg):
                        b.configure(state="normal")
                    messagebox.showerror("Error", item[1])
                    self.set_status("Error — see log.")
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------ validation
    def _validate(self):
        inp = self.input_file.get().strip()
        out = self.output_file.get().strip()
        if not inp or not os.path.isfile(inp):
            messagebox.showwarning("Missing input", "Please choose a valid input CSV.")
            return None
        if not out:
            messagebox.showwarning("Missing output", "Please choose an output CSV path.")
            return None
        if not email_scraper.available():
            messagebox.showerror("Crawler not found",
                                 "email_extractor could not be found. Set the "
                                 "EMAIL_EXTRACTOR_DIR environment variable.")
            return None
        return inp, out

    # --------------------------------------------------------- foreground run
    def _run_foreground(self):
        v = self._validate()
        if not v or self.busy:
            return
        inp, out = v
        self.busy = True
        self.btn_fg.configure(state="disabled")
        self.btn_bg.configure(state="disabled")
        self.set_status("Working…")
        self.log("=" * 60)
        self.log(f"[foreground] {inp} -> {out}")

        kw = dict(url_col=self.url_col.get().strip() or "website",
                  email_col=self.email_col.get().strip() or "emails",
                  workers=max(1, self.workers.get()), pages=max(1, self.pages.get()),
                  only_missing=self.only_missing.get(),
                  prefilter=self.prefilter.get(),
                  reject_roles=core.email_verifier.load_reject_roles(),
                  dedupe=True,
                  google_fallback=self.google_fallback.get())

        def cb(st):
            self.q.put(("progress", st.get("done", 0), st.get("total", 1)))
            self.set_status(f"Crawled {st.get('done',0)}/{st.get('total',0)} — "
                            f"{st.get('found',0)} site(s) with emails")

        def wrapped():
            try:
                summary = core.run_extraction(inp, out, progress_cb=cb, **kw)
                self.q.put(("done", lambda: self._fg_done(out, summary)))
            except Exception:
                self.q.put(("error", traceback.format_exc()))

        threading.Thread(target=wrapped, daemon=True).start()

    def _fg_done(self, out, summary):
        final = summary.get("final_file", out)
        self.set_status(f"Complete — {summary.get('found',0)}/{summary.get('total',0)} "
                        f"sites, {summary.get('emails_added',0)} emails, "
                        f"{summary.get('still_empty',0)} empty.")
        self.log(f"Saved -> {final}")
        self._refresh_jobs()
        extra = ""
        if "extracted_ready" in summary:
            extra = (f"Final emails    : {summary.get('extracted_ready',0)} "
                     f"(max 5 per domain)\n"
                     f"Filtered out    : {summary.get('extracted_filtered',0)}\n"
                     f"   -> {os.path.basename(final)}\n\n")
        if messagebox.askyesno("Done", "Extraction complete.\n\n"
                               f"Sites crawled : {summary.get('total',0)}\n"
                               f"With emails    : {summary.get('found',0)}\n"
                               f"Email rows     : {summary.get('emails_added',0)}\n"
                               f"Still empty     : {summary.get('still_empty',0)}\n\n"
                               + extra +
                               "Open the output folder?"):
            os.startfile(os.path.dirname(os.path.abspath(final)))

    # --------------------------------------------------------- background run
    def _run_background(self):
        v = self._validate()
        if not v:
            return
        inp, out = v
        if not os.path.isfile(WORKER_SCRIPT):
            messagebox.showerror("Not found", f"Worker not found:\n{WORKER_SCRIPT}")
            return

        # resume vs overwrite if a status file already exists for this output
        if core.read_status(out) is not None:
            if not messagebox.askyesno(
                    "Resume?", "A previous job for this output exists.\n\n"
                    "Yes = resume (skip already-crawled sites)\n"
                    "No  = start over (overwrite)"):
                extra = ["--no-resume"]
            else:
                extra = []
        else:
            extra = []

        exe = sys.executable
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(pyw):
            exe = pyw
        cmd = [exe, WORKER_SCRIPT, inp, out,
               "--url-col", self.url_col.get().strip() or "website",
               "--email-col", self.email_col.get().strip() or "emails",
               "--workers", str(max(1, self.workers.get())),
               "--pages", str(max(1, self.pages.get()))]
        if not self.only_missing.get():
            cmd.append("--all")
        if not self.prefilter.get():
            cmd.append("--no-prefilter")
        if self.google_fallback.get():
            cmd.append("--google")
        cmd += extra

        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
        try:
            subprocess.Popen(cmd, cwd=_THIS_DIR, close_fds=True, creationflags=flags)
        except Exception as e:
            messagebox.showerror("Launch failed", str(e))
            return

        # Store the command too: that is what lets "Resume unfinished jobs"
        # (and the logon auto-resume) restart this exact run after a reboot.
        self._register_job(inp, out, cmd=cmd)
        self.log(f"[background] launched -> {out}")
        self.set_status("Background job launched. You can close this window; it "
                        "keeps running and will notify you when done.")
        self._refresh_jobs()

    # ------------------------------------------------------------- merge all
    def _merge_extracted(self):
        """Combine all extracted-email CSVs in a folder into ONE final file,
        re-running validation + duplicate filters across everything."""
        if self.busy:
            return
        start = (os.path.dirname(self.output_file.get().strip())
                 or os.path.dirname(self.input_file.get().strip()) or _THIS_DIR)
        folder = filedialog.askdirectory(
            title=f"Select the folder holding the extracted CSVs "
                  f"(usually a campaign's {layout.DIR_ACTIVE_READY})",
            initialdir=start)
        if not folder:
            return
        # No new folder: the merged file is saved wherever you picked.
        out = filedialog.asksaveasfilename(
            title="Save merged validated file", initialdir=folder,
            initialfile="All_" + READY_FILENAME,
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")])
        if not out:
            return

        self.busy = True
        for b in (self.btn_fg, self.btn_bg, self.btn_merge):
            b.configure(state="disabled")
        self.set_status("Merging extracted files…")
        self.log("=" * 60)
        self.log(f"[merge] {folder} -> {out}")
        rr = core.email_verifier.load_reject_roles()

        def wrapped():
            try:
                summary = core.merge_extracted(folder, out, reject_roles=rr,
                                               dedupe=True, log=self.log)
                self.q.put(("done", lambda: self._merge_done(summary)))
            except Exception:
                self.q.put(("error", traceback.format_exc()))

        threading.Thread(target=wrapped, daemon=True).start()

    def _merge_done(self, s):
        self.set_status(f"Merged {s['files']} file(s) → {s['ready']} unique valid "
                        f"emails ({s['filtered']} filtered).")
        self._refresh_jobs()
        if messagebox.askyesno("Merged", "Merge complete.\n\n"
                               f"Files merged   : {s['files']}\n"
                               f"Rows read       : {s['total_rows']}\n"
                               f"Unique & valid  : {s['ready']}\n"
                               f"Filtered out    : {s['filtered']}\n\n"
                               f"Saved: {os.path.basename(s['out_path'])}\n\n"
                               "Open the folder?"):
            os.startfile(os.path.dirname(os.path.abspath(s['out_path'])))

    # ------------------------------------------------------------- jobs store
    # The registry itself lives in email_extract_core so the headless worker
    # sees exactly the same list (that is what --resume-unfinished reads).
    def _load_registry(self):
        return core.load_jobs()

    def _save_registry(self, jobs):
        core.save_jobs(jobs)

    def _register_job(self, inp, out, cmd=None, kind="file"):
        """Record a launched job WITH the command that started it, so it can be
        restarted later if it is interrupted."""
        core.register_job(out, input_path=inp, cmd=cmd, kind=kind)

    # ------------------------------------------------------ resume / autostart
    def _resume_unfinished(self):
        """Restart every job that was interrupted (reboot, crash, kill)."""
        jobs = core.unfinished_jobs()
        if not jobs:
            messagebox.showinfo("Nothing to resume",
                                "Every registered job is finished or was "
                                "stopped on purpose.")
            return
        names = "\n".join(f"  • {os.path.basename(j.get('output',''))} "
                          f"({core.job_state(j)})" for j in jobs[:12])
        more = f"\n  … and {len(jobs) - 12} more" if len(jobs) > 12 else ""
        if not messagebox.askyesno(
                "Resume unfinished jobs?",
                f"{len(jobs)} job(s) never finished:\n\n{names}{more}\n\n"
                "Each one continues from its checkpoint — sites already "
                "crawled are not crawled again.\n\nRestart them now?"):
            return
        started = worker.relaunch_unfinished(log=self.log)
        self.set_status(f"Resumed {started} job(s) in the background.")
        self._refresh_jobs()

    def _toggle_autostart(self):
        """Install/remove the Startup-folder shortcut that resumes unfinished
        jobs at every logon."""
        try:
            if self.autostart.get():
                path = worker.autostart_enable()
                self.log(f"[auto-resume] installed -> {path}")
                messagebox.showinfo(
                    "Auto-resume is on",
                    "Unfinished jobs will restart automatically the next time "
                    "you log in to Windows.\n\nNote: nothing can run while the "
                    "PC is off — the job continues once you log back in.")
            else:
                worker.autostart_disable()
                self.log("[auto-resume] removed")
        except Exception as e:
            self.autostart.set(worker.autostart_enabled())
            messagebox.showerror("Auto-resume", str(e))

    def _selected_output(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def _stop_selected(self):
        out = self._selected_output()
        if not out:
            return
        try:
            open(core.stop_path(out), "w").close()
            self.set_status(f"Stop requested for {os.path.basename(out)} "
                            "(finishes the site in flight).")
        except Exception as e:
            messagebox.showerror("Stop failed", str(e))

    def _open_selected(self):
        out = self._selected_output()
        if out:
            folder = os.path.dirname(os.path.abspath(out))
            if os.path.isdir(folder):
                os.startfile(folder)

    def _remove_selected(self):
        out = self._selected_output()
        if not out:
            return
        st = core.read_status(out)
        if st and st.get("state") == "running":
            if not messagebox.askyesno("Still running",
                                       "This job looks like it is still running. "
                                       "Remove it from the list anyway?"):
                return
        jobs = [j for j in self._load_registry() if j.get("output") != out]
        self._save_registry(jobs)
        self._refresh_jobs()

    def _refresh_jobs(self):
        self.tree.delete(*self.tree.get_children())
        for j in self._load_registry():
            out = j.get("output", "")
            st = core.read_status(out) or {}
            state = core.job_state(j)
            total = st.get("total", 0)
            done = st.get("done", 0)
            found = st.get("found", "")
            upd = st.get("updated_at")
            upd_txt = time.strftime("%H:%M:%S", time.localtime(upd)) if upd else ""
            prog = f"{done}/{total}" if total else ""
            self.tree.insert("", "end", iid=out,
                             values=(os.path.basename(out), state, prog, found, upd_txt))

        # Say plainly whether anything is sitting half-done.
        n = len(core.unfinished_jobs())
        self.unfinished_info.set(
            f"{n} job(s) not finished — click Resume" if n else "")
        # auto-refresh while the window is open
        self.after(2500, self._refresh_jobs)


if __name__ == "__main__":
    ExtractorApp().mainloop()
