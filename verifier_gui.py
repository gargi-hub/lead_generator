#!/usr/bin/env python3
"""
Website + Email pipeline — step-by-step GUI wizard.

Orchestrates the existing logic in websitechk.py and email_verifier.py and walks
you through it one gated step at a time (each step waits for you to click
"Continue" before the next begins):

  Step 1  Clean up the input CSV   (expand multi-email cells, strip junk,
                                    lowercase, dedupe) and SPLIT it into
                                    "with emails" and "without emails"
  Step 2  Check websites           (active vs inactive) -> chunked files.
                                    Each unique domain is checked ONCE and
                                    remembered in domain_cache, so a domain
                                    verified in any earlier run is never
                                    checked again.
  Step 3  Offline email pre-filter (syntax / disposable / dedupe) ->
                                    verify_these (send to paid tool) vs filtered_out

By default ONLY the rows that have an email address are processed. The no-email
rows are saved to their own file; after the run you are asked whether to process
them too (default: no — re-upload that file later if you want them).

Everything is written into a tidy, named folder structure under your chosen
output location. Pure standard-library GUI (Tkinter) — no extra installs.

Run:  python verifier_gui.py
"""

from __future__ import annotations

import csv
import os
import queue
import subprocess
import sys
import threading
import traceback
from datetime import datetime

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# Make sure we can import the sibling modules regardless of cwd.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pandas as pd
import websitechk
import email_verifier
import pipeline_layout as layout
import pipeline_steps as steps
from domain_cache import DomainCache

# The actual work of steps 1 and 3 lives in pipeline_steps, so this wizard and
# the unattended runner (auto_pipeline.py) produce byte-identical campaigns.
RotatingCsvWriter = steps.RotatingCsvWriter


# --------------------------------------------------------------------------- #
# Folder / naming layout  (rename here if you ever want different names)
# --------------------------------------------------------------------------- #

# Where output goes. Empty = save right next to the input CSV (in the SAME
# folder you uploaded it from). Inside that folder, each run gets a campaign
# subfolder named after the CSV, so results stay together and easy to find.
# (Type a path into the Output-folder box to override this per run.)
DEFAULT_OUTPUT_BASE = ""

# ---- files/folders created inside each campaign folder --------------------- #
# The names all live in pipeline_layout.py — ONE place, shared with the other
# tools, so the numbering can never drift apart. Kept intentionally minimal
# (user asked for few files): three deliverable folders, the cleanup folder and
# one report. NO intermediate website-status files (held in memory), NO
# filtered-out files (counted only), and 04 holds ONLY Active stores with no
# email.
SUMMARY_FILENAME          = layout.SUMMARY_FILENAME
SUMMARY_NO_EMAIL_FILENAME = layout.SUMMARY_NO_EMAIL_FILENAME

# Cleanup writes TWO files, into their own 01 folder. Only the "with emails" one
# is processed by default — that is the data that can actually become a
# Reoon-ready address. The "no emails" file is parked; process it later only if
# you choose to. Both keep EVERY column of the uploaded file.
DIR_CLEANED                 = layout.DIR_CLEANED
CLEANED_WITH_EMAIL_FILENAME = layout.CLEANED_WITH_EMAIL_FILENAME
CLEANED_NO_EMAIL_FILENAME   = layout.CLEANED_NO_EMAIL_FILENAME
# Government/military/education/research rows pulled out at cleanup, and the
# still-eligible rows worth a human glance.
EXCLUDED_FILENAME           = layout.EXCLUDED_FILENAME
REVIEW_FILENAME             = layout.REVIEW_FILENAME

DIR_ACTIVE_READY   = layout.DIR_ACTIVE_READY      # (1) SEND to Reoon
DIR_INACTIVE_READY = layout.DIR_INACTIVE_READY    # (2) inactive, valid email
DIR_NO_EMAIL       = layout.DIR_NO_EMAIL          # (3) Active, no email

# File-name prefixes inside those folders (files roll to _001, _002, …).
SUF_READY   = steps.SUF_READY    # active_ready_NNN.csv / inactive_ready_NNN.csv
SUF_NOEMAIL = steps.SUF_NOEMAIL  # active_no_email_NNN.csv (active only)

NAME_ACTIVE   = "active"
NAME_INACTIVE = "inactive"

LABEL_ACTIVE   = "Active"
LABEL_INACTIVE = "Inactive"


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

class _StdoutToQueue:
    """Temporarily redirect print() output into the GUI log."""

    def __init__(self, log):
        self.log = log
        self._buf = ""

    def write(self, text):
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self.log(line)

    def flush(self):
        if self._buf.strip():
            self.log(self._buf)
        self._buf = ""


def find_csv_files(directory, prefix=None):
    """CSV files in `directory`, optionally only those named '<prefix>_*.csv'."""
    out = []
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            if not name.lower().endswith(".csv"):
                continue
            if prefix and not name.startswith(prefix + "_"):
                continue
            out.append(os.path.join(directory, name))
    return out


# --------------------------------------------------------------------------- #
# The wizard
# --------------------------------------------------------------------------- #

class WizardApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Website + Email Verification Pipeline")
        self.geometry("860x680")
        self.minsize(760, 600)

        self.q: queue.Queue = queue.Queue()
        self.busy = False

        # shared state across steps
        self.input_file = tk.StringVar()
        self.output_base = tk.StringVar(value=DEFAULT_OUTPUT_BASE)
        self.campaign = tk.StringVar()
        self.dest_preview = tk.StringVar(value="")
        self.output_base.trace_add("write", lambda *a: self._update_dest_preview())
        self.campaign.trace_add("write", lambda *a: self._update_dest_preview())
        # No source picker: BuiltWith, Storeleads and any file this pipeline
        # produced itself all work the same way. Leave these blank and the two
        # columns that matter are detected from the file (see websitechk).
        self.url_col = tk.StringVar(value="")
        self.email_col = tk.StringVar(value="")
        self.records_per_file = tk.IntVar(value=25000)
        self.noemail_per_file = tk.IntVar(value=25000)
        self.workers = tk.IntVar(value=20)
        self.dedupe = tk.BooleanVar(value=True)
        self.reject_roles_enabled = tk.BooleanVar(value=True)
        self.verify_active = tk.BooleanVar(value=True)
        self.verify_inactive = tk.BooleanVar(value=True)
        # Skip domains we have already verified in ANY earlier run.
        self.use_cache = tk.BooleanVar(value=True)
        self.recheck_days = tk.IntVar(value=0)      # 0 = cached forever
        self.cache_info = tk.StringVar(value="")

        self.run_dir = None
        self.clean_df = None              # the set currently being processed
        self.df_no_email = None           # parked rows with no email address
        self.pass_name = "with_email"     # or "no_email" (second, optional pass)
        self.url_col_actual = None
        self.email_col_actual = None
        self.rows_active = []
        self.rows_inactive = []
        self._cache = None
        self._finished = False            # True only on the completion screen

        self._build_chrome()
        self.show_step1()
        self.after(100, self._poll_queue)

    # ---- persistent chrome (header, content area, log, progress) ---------- #

    def _build_chrome(self):
        # Top toolbar — always visible so the standalone Email Extractor can be
        # launched at ANY time, independently of where you are in the wizard.
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", padx=16, pady=(10, 0))
        ttk.Button(toolbar, text="🔎  Open Email Extractor",
                   command=self._launch_extractor).pack(side="right")
        ttk.Button(toolbar, text="✅  Filter emails → Reoon-ready",
                   command=self._filter_emails_file).pack(side="right", padx=8)

        self.header = ttk.Label(self, text="", font=("Segoe UI", 15, "bold"))
        self.header.pack(anchor="w", padx=16, pady=(10, 0))
        self.subhead = ttk.Label(self, text="", foreground="#555")
        self.subhead.pack(anchor="w", padx=16, pady=(0, 8))

        self.content = ttk.Frame(self)
        self.content.pack(fill="x", padx=16, pady=4)

        # log + progress at the bottom, always visible
        bottom = ttk.LabelFrame(self, text="Progress log")
        bottom.pack(fill="both", expand=True, padx=16, pady=(8, 4))
        self.logbox = tk.Text(bottom, height=12, wrap="word", state="disabled",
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

    # ---- verified-domain cache ------------------------------------------- #

    def cache(self):
        """The shared already-verified-domains store (opened on first use)."""
        if self._cache is None:
            self._cache = DomainCache()
        return self._cache

    def _refresh_cache_info(self):
        try:
            by_status = self.cache().count_by_status()
            total = sum(by_status.values())
            self.cache_info.set(
                f"{total:,} domains already verified "
                f"({by_status.get('Active', 0):,} active / "
                f"{by_status.get('Dead', 0):,} inactive)")
        except Exception as e:
            self.cache_info.set(f"(cache unavailable: {e})")

    def _clear_cache(self):
        if not messagebox.askyesno(
                "Clear cache",
                "Forget EVERY verified domain?\n\nThe next run will have to "
                "check them all again over the network.", default=messagebox.NO):
            return
        n = self.cache().clear()
        self.log(f"Cache cleared — {n} domains forgotten.")
        self._refresh_cache_info()

    def _forget_inactive(self):
        """Escape hatch: if a run wrongly marked live stores Inactive, drop just
        those entries so they get a fresh check next time."""
        if not messagebox.askyesno(
                "Re-check inactive domains",
                "Forget every domain currently cached as INACTIVE so they are "
                "checked again on the next run?", default=messagebox.NO):
            return
        n = self.cache().forget_status("Dead")
        self.log(f"Forgot {n} inactive domains — they will be re-checked.")
        self._refresh_cache_info()

    def _launch_extractor(self):
        """Start email_extractor_gui.py as a separate, independent process."""
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "email_extractor_gui.py")
        if not os.path.isfile(script):
            messagebox.showerror("Not found",
                                 f"Could not find:\n{script}")
            return
        # Prefer pythonw.exe (no extra console window) when available.
        exe = sys.executable
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(pyw):
            exe = pyw
        try:
            subprocess.Popen([exe, script], cwd=os.path.dirname(script))
            self.set_status("Launched the Email Extractor in a separate window.")
            self.log("Opened Email Extractor (separate process).")
        except Exception as e:
            messagebox.showerror("Launch failed", str(e))

    def _filter_emails_file(self):
        """Upload any emails CSV (e.g. the merged extracted emails) and turn it
        into ONE Reoon-ready file: validate, drop invalid/role, remove dupes."""
        if self.busy:
            messagebox.showinfo("Busy", "A task is already running — please wait.")
            return
        path = filedialog.askopenfilename(
            title="Select an emails CSV to filter & validate",
            filetypes=[("CSV files", "*.csv"), ("All", "*.*")])
        if not path:
            return
        default_out = os.path.splitext(path)[0] + "_reoon_ready.csv"
        out = filedialog.asksaveasfilename(
            title="Save Reoon-ready file", initialdir=os.path.dirname(path),
            initialfile=os.path.basename(default_out), defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")])
        if not out:
            return

        reject_roles = (email_verifier.load_reject_roles()
                        if self.reject_roles_enabled.get() else None)
        dedupe = self.dedupe.get()
        self.set_status("Filtering & validating emails…")
        self.log("=" * 60)
        self.log(f"[filter] {path}")
        if reject_roles:
            self.log(f"   deleting {len(reject_roles)} role types; dedupe={dedupe}")
        self._filter_result = None

        def work():
            self._filter_result = email_verifier.filter_file(
                path, out, reject_roles=reject_roles, dedupe=dedupe, log=self.log)

        self.run_worker(work, self._filter_file_done)

    def _filter_file_done(self):
        r = self._filter_result or {}
        self.set_status(f"Filtered — {r.get('clean', 0)} clean emails ready for Reoon.")
        reasons = r.get("reasons", {})
        rtxt = "".join(f"   - {k}: {v}\n" for k, v in reasons.items() if v)
        out = r.get("output", "")
        if messagebox.askyesno(
                "Reoon-ready file created",
                f"Clean (send to Reoon) : {r.get('clean', 0)}\n"
                f"Filtered out           : {r.get('filtered', 0)}\n"
                + (rtxt if rtxt else "")
                + f"Rows with no email     : {r.get('no_email', 0)}\n\n"
                f"Saved: {os.path.basename(out)}\n\nOpen the folder?"):
            os.startfile(os.path.dirname(os.path.abspath(out)))

    def _clear_content(self):
        for w in self.content.winfo_children():
            w.destroy()

    # ---- logging / progress (thread-safe via queue) ---------------------- #

    def log(self, msg):
        self.q.put(("log", msg))

    def set_status(self, msg):
        self.q.put(("status", msg))

    def set_progress(self, done, total):
        self.q.put(("progress", done, total))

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
                    done, total = item[1], item[2]
                    self.progress.configure(maximum=max(total, 1), value=done)
                elif kind == "done":
                    self.busy = False
                    item[1]()        # success callback (runs in main thread)
                elif kind == "error":
                    self.busy = False
                    messagebox.showerror("Error", item[1])
                    self.set_status("Error — see log.")
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def run_worker(self, target, on_done):
        """Run `target()` in a thread; call on_done() in main thread on success."""
        if self.busy:
            return
        self.busy = True

        def wrapped():
            try:
                target()
                self.q.put(("done", on_done))
            except Exception:
                self.q.put(("error", traceback.format_exc()))

        threading.Thread(target=wrapped, daemon=True).start()

    # --------------------------------------------------------------------- #
    # STEP 1 — setup + cleanup
    # --------------------------------------------------------------------- #

    def show_step1(self):
        self._clear_content()
        self.header.configure(text="Step 1 of 3 — Clean up the input CSV")
        self.subhead.configure(
            text="Expand multi-email cells, strip junk, lowercase, remove "
                 "duplicates, and pull out every government / military / "
                 "education / research record. EVERY column of your file is "
                 "kept, with website first and email second. The result is "
                 "split into WITH emails (processed now) and WITHOUT emails "
                 "(saved, not processed).")

        f = self.content
        r = 0
        # ---- what this step does with columns (no source picker needed) ------
        sf = ttk.LabelFrame(f, text="Columns")
        sf.grid(row=r, column=0, columnspan=3, sticky="we", pady=(2, 8))
        ttk.Label(sf, foreground="#555", wraplength=740, justify="left",
                  text=f"Any export works — BuiltWith, Storeleads, or a file "
                       f"this pipeline made earlier. The website and email "
                       f"columns are found automatically (by name, else by "
                       f"position and content) and renamed to "
                       f"'{websitechk.URL_COLUMN}' and "
                       f"'{websitechk.EMAIL_COLUMN}'.\n"
                       f"{DIR_CLEANED} keeps ALL your columns. The later files "
                       f"keep website + email + up to "
                       f"{len(websitechk.KEEP_COLUMNS)} useful columns if your "
                       f"file has them.\n"
                       f"Government, military, education and research domains "
                       f"(.gov.in, .mil, .ac.uk, .edu, .res.in …) are removed "
                       f"here and saved to {EXCLUDED_FILENAME} — .org and other "
                       f"commercial extensions are NOT touched.").grid(
            row=0, column=0, columnspan=4, sticky="w", padx=10, pady=6)
        r += 1
        ttk.Label(f, text="Input CSV:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.input_file, width=70).grid(row=r, column=1, sticky="we")
        ttk.Button(f, text="Browse…", command=self._pick_input).grid(row=r, column=2, padx=4)
        r += 1
        ttk.Label(f, text="Output folder:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.output_base, width=70).grid(row=r, column=1, sticky="we")
        ttk.Button(f, text="Browse…", command=self._pick_output).grid(row=r, column=2, padx=4)
        r += 1
        ttk.Label(f, text="Campaign name:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.campaign, width=40).grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(f, text="URL column:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.url_col, width=20).grid(row=r, column=1, sticky="w")
        ttk.Label(f, text="(leave blank = detect it — fill in only if the "
                          "wrong column is picked)",
                  foreground="#777").grid(row=r, column=2, sticky="w", padx=4)
        r += 1
        ttk.Label(f, text="Email column:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.email_col, width=20).grid(row=r, column=1, sticky="w")
        ttk.Label(f, text="(leave blank = detect it)",
                  foreground="#777").grid(row=r, column=2, sticky="w", padx=4)
        r += 1
        ttk.Label(f, textvariable=self.dest_preview, foreground="#0a7a3c",
                  wraplength=760, justify="left").grid(
            row=r, column=0, columnspan=3, sticky="w", pady=(4, 0))
        r += 1

        f.columnconfigure(1, weight=1)
        self.btn_step1 = ttk.Button(f, text="▶  Run cleanup", command=self._run_cleanup)
        self.btn_step1.grid(row=r, column=1, sticky="w", pady=12)
        self._update_dest_preview()

    def _compute_run_dir(self):
        """Campaign folder path. Defaults to the input CSV's own folder (so output
        lands next to the file you uploaded). Guards against double-nesting when
        the chosen output folder already ends with the campaign name."""
        base = self.output_base.get().strip()
        if not base:
            inp = self.input_file.get().strip()
            base = os.path.dirname(os.path.abspath(inp)) if inp else os.getcwd()
        base = os.path.normpath(base)
        camp = self.campaign.get().strip()
        if not camp:
            return base
        if os.path.basename(base).lower() == camp.lower():
            return base
        return os.path.join(base, camp)

    def _update_dest_preview(self):
        try:
            self.dest_preview.set("Files will be saved to:   " + self._compute_run_dir())
        except Exception:
            pass

    def _pick_input(self):
        path = filedialog.askopenfilename(
            title="Select input CSV", filetypes=[("CSV files", "*.csv"), ("All", "*.*")])
        if path:
            self.input_file.set(path)
            # default the output to the SAME folder the CSV was uploaded from
            if not self.output_base.get():
                self.output_base.set(os.path.dirname(os.path.abspath(path)))
            if not self.campaign.get():
                base = os.path.splitext(os.path.basename(path))[0]
                self.campaign.set(base)
            self._update_dest_preview()

    def _pick_output(self):
        path = filedialog.askdirectory(title="Select base output folder "
                                             "(a campaign subfolder is created inside)")
        if path:
            self.output_base.set(path)

    def _run_cleanup(self):
        inp = self.input_file.get().strip()
        if not inp or not os.path.isfile(inp):
            messagebox.showwarning("Missing input", "Please choose a valid input CSV.")
            return
        if not self.campaign.get().strip():
            self.campaign.set(datetime.now().strftime("run_%Y%m%d_%H%M"))

        self.run_dir = self._compute_run_dir()
        os.makedirs(self.run_dir, exist_ok=True)
        self.btn_step1.configure(state="disabled")
        self.set_status("Cleaning up…")
        self.log("=" * 60)
        self.log(f"Run folder: {self.run_dir}")

        # Read the Tk variables HERE, on the main thread — a worker thread must
        # not touch Tk objects. Blank = let websitechk detect the column.
        url_col = self.url_col.get().strip() or None
        email_col = self.email_col.get().strip() or None
        run_dir = self.run_dir

        def work():
            old = sys.stdout
            sys.stdout = _StdoutToQueue(self.log)
            try:
                df, ucol, ecol = websitechk.expand_emails(inp, url_col, email_col)
            finally:
                sys.stdout = old

            clean_dir = os.path.join(run_dir, DIR_CLEANED)
            os.makedirs(clean_dir, exist_ok=True)

            # Government / military / education / research records come out
            # HERE, before the with/no-email split, so they cannot reach the
            # Reoon folders, the no-email file OR the email extractor.
            df, excl_df, rev_df, dstats = websitechk.apply_domain_rules(
                df, ucol, ecol, log=self.log)
            if len(excl_df):
                p = os.path.join(clean_dir, EXCLUDED_FILENAME)
                excl_df.to_csv(p, index=False)
                self.log(f"Saved -> {p}  ({len(excl_df)} rows EXCLUDED — "
                         f"never mailed)")
            if len(rev_df):
                p = os.path.join(clean_dir, REVIEW_FILENAME)
                rev_df.to_csv(p, index=False)
                self.log(f"Saved -> {p}  ({len(rev_df)} rows flagged for "
                         f"review — still in the campaign)")

            # Split: only rows that HAVE an email go through the pipeline now.
            with_df, no_df = websitechk.split_by_email(df, ecol)
            with_path = os.path.join(clean_dir, CLEANED_WITH_EMAIL_FILENAME)
            with_df.to_csv(with_path, index=False)
            self.log(f"Saved -> {with_path}  ({len(with_df)} rows WITH email)")

            no_path = os.path.join(clean_dir, CLEANED_NO_EMAIL_FILENAME)
            if len(no_df):
                no_df.to_csv(no_path, index=False)
                self.log(f"Saved -> {no_path}  ({len(no_df)} rows WITHOUT email"
                         f" — parked, not processed)")
            else:
                no_path = ""

            self.clean_df = with_df
            self.df_no_email = no_df
            self.no_email_path = no_path
            self.pass_name = "with_email"
            self.url_col_actual = ucol
            self.email_col_actual = ecol
            self.clean_stats = dict(websitechk.LAST_RUN_STATS)
            self.clean_stats.update(dstats)
            self.clean_stats["with_email_rows"] = len(with_df)
            self.clean_stats["no_email_rows"] = len(no_df)

        self.run_worker(work, self._cleanup_done)

    def _cleanup_done(self):
        n_with, n_no = len(self.clean_df), len(self.df_no_email)
        self.set_status(f"Cleanup complete — {n_with} rows with email, "
                        f"{n_no} without.")
        if not n_with:
            messagebox.showwarning(
                "No emails found",
                "None of the cleaned rows contain an email address.\n\n"
                f"All {n_no} rows were saved to {CLEANED_NO_EMAIL_FILENAME}. "
                "Run them through the Email Extractor first, or choose to "
                "process the no-email set on the next screen.")
        self._gate(
            f"Cleanup finished.\n\n"
            f"    WITH email    : {n_with:,} rows  →  will be processed now\n"
            f"    WITHOUT email : {n_no:,} rows  →  saved to "
            f"{CLEANED_NO_EMAIL_FILENAME}, NOT processed\n\n"
            f"You'll be asked about the no-email rows once this run finishes.",
            "▶  Continue to Step 2: Check websites (rows with email)",
            self.show_step2)

    # --------------------------------------------------------------------- #
    # STEP 2 — website check
    # --------------------------------------------------------------------- #

    def show_step2(self):
        self._clear_content()
        which = ("rows WITH an email" if self.pass_name == "with_email"
                 else "rows WITHOUT an email")
        self.header.configure(text="Step 2 of 3 — Check websites (Active / Inactive)")
        self.subhead.configure(
            text=f"Checking {which}. Each site is checked once (DNS + HTTP + "
                 "dead-store content) — repeated domains in the file and domains "
                 "verified in earlier runs are not checked again.")

        f = self.content
        ttk.Label(f, text="Records per file:").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Spinbox(f, from_=1000, to=1000000, increment=1000, width=12,
                    textvariable=self.records_per_file).grid(row=0, column=1, sticky="w")
        ttk.Label(f, text="(e.g. 25000 — a new file starts after this many rows)",
                  foreground="#777").grid(row=0, column=2, sticky="w", padx=8)

        ttk.Label(f, text="Parallel workers:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Spinbox(f, from_=1, to=100, increment=1, width=12,
                    textvariable=self.workers).grid(row=1, column=1, sticky="w")
        ttk.Label(f, text="(20 is safe; raising it too far can rate-limit DNS)",
                  foreground="#777").grid(row=1, column=2, sticky="w", padx=8)

        # ---- already-verified domains ------------------------------------ #
        cf = ttk.LabelFrame(f, text="Already-verified domains (saves the most time)")
        cf.grid(row=2, column=0, columnspan=3, sticky="we", pady=(10, 4))
        ttk.Checkbutton(cf, text="Skip domains already verified in a previous run",
                        variable=self.use_cache).grid(row=0, column=0, columnspan=3,
                                                      sticky="w", padx=8, pady=(6, 2))
        ttk.Label(cf, text="Re-check if older than (days):").grid(
            row=1, column=0, sticky="w", padx=8, pady=2)
        ttk.Spinbox(cf, from_=0, to=3650, increment=30, width=8,
                    textvariable=self.recheck_days).grid(row=1, column=1, sticky="w")
        ttk.Label(cf, text="0 = never re-check", foreground="#777").grid(
            row=1, column=2, sticky="w", padx=8)
        ttk.Label(cf, textvariable=self.cache_info, foreground="#0a7a3c").grid(
            row=2, column=0, columnspan=3, sticky="w", padx=8, pady=(4, 2))
        cbtns = ttk.Frame(cf)
        cbtns.grid(row=3, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 8))
        ttk.Button(cbtns, text="Re-check inactive ones",
                   command=self._forget_inactive).pack(side="left", padx=2)
        ttk.Button(cbtns, text="Clear cache", command=self._clear_cache).pack(
            side="left", padx=2)
        cf.columnconfigure(2, weight=1)
        f.columnconfigure(2, weight=1)
        self._refresh_cache_info()

        ttk.Label(f, text=f"To check: {len(self.clean_df)} rows",
                  font=("Segoe UI", 10, "bold")).grid(row=3, column=0, columnspan=2,
                                                      sticky="w", pady=(10, 4))
        self.btn_step2 = ttk.Button(f, text="▶  Run website check",
                                    command=self._run_websites)
        self.btn_step2.grid(row=4, column=1, sticky="w", pady=10)

    def _run_websites(self):
        nworkers = max(1, self.workers.get())
        self.btn_step2.configure(state="disabled")
        self.set_status("Checking websites…")

        rows = self.clean_df.to_dict("records")
        url_col = self.url_col_actual
        cache = self.cache() if self.use_cache.get() else None
        max_age = max(0, self.recheck_days.get())

        def work():
            # Results are held in memory and passed straight to Step 3 — no
            # intermediate files written (keeps the output folder tidy).
            self.log(f"Checking {len(rows)} rows with {nworkers} workers…")

            def on_progress(done, total):
                self.set_progress(done, total)
                self.set_status(f"Checked {done}/{total} new domains "
                                f"({total - done} left)")

            active, inactive, stats = websitechk.check_rows(
                rows, url_col, workers=nworkers, cache=cache,
                max_age_days=max_age, label_active=LABEL_ACTIVE,
                label_inactive=LABEL_INACTIVE, log=self.log,
                progress=on_progress)

            self.rows_active = active
            self.rows_inactive = inactive
            self._w_active, self._w_inactive = len(active), len(inactive)
            self._w_stats = stats
            self.log(f"Active: {len(active)}  |  Inactive: {len(inactive)}  "
                     f"|  {stats['cache_hits']} domains reused from cache, "
                     f"{stats['network_checks']} newly checked")

        self.run_worker(work, self._websites_done)

    def _websites_done(self):
        st = getattr(self, "_w_stats", {})
        self._refresh_cache_info()
        self.set_status(f"Website check complete — {self._w_active} active, "
                        f"{self._w_inactive} inactive "
                        f"({st.get('cache_hits', 0)} skipped via cache).")
        self._gate(
            f"Website checking finished.\n\n"
            f"    Unique domains  : {st.get('unique_domains', 0):,}\n"
            f"    From cache      : {st.get('cache_hits', 0):,} (no network)\n"
            f"    Newly checked   : {st.get('network_checks', 0):,}\n\n"
            f"Continue to email pre-filtering?",
            "▶  Continue to Step 3: Email pre-filter", self.show_step3)

    # --------------------------------------------------------------------- #
    # STEP 3 — offline email pre-filter
    # --------------------------------------------------------------------- #

    def show_step3(self):
        self._clear_content()
        self.header.configure(text="Step 3 of 3 — Sort emails into the deliverable folders")
        self.subhead.configure(
            text="Free offline checks (syntax, disposable, role, dedupe). Valid "
                 "emails → the Ready_For_Reoon folders. Junk/duplicate/role are "
                 "just counted (not saved). 04_Stores_Without_Email keeps ONLY "
                 "Active stores that have no email.")

        f = self.content
        ttk.Checkbutton(f, text="Process Active stores",
                        variable=self.verify_active).grid(row=0, column=0, sticky="w", pady=2)
        ttk.Checkbutton(f, text="Process Inactive stores",
                        variable=self.verify_inactive).grid(row=1, column=0, sticky="w", pady=2)
        ttk.Checkbutton(f, text="Remove duplicates (incl. Gmail dot/+tag aliases)",
                        variable=self.dedupe).grid(row=2, column=0, sticky="w", pady=(8, 2))

        ttk.Checkbutton(f, text="Delete role-based emails (noreply@, billing@, "
                               "legal@ …) — not sent to the paid tool",
                        variable=self.reject_roles_enabled).grid(
            row=3, column=0, sticky="w", pady=2)
        ttk.Button(f, text="Manage list…", command=self._manage_roles).grid(
            row=3, column=1, sticky="w")

        ttk.Label(f, text="Records per Ready file:").grid(row=4, column=0, sticky="w", pady=(8, 2))
        ttk.Spinbox(f, from_=1000, to=1000000, increment=1000, width=12,
                    textvariable=self.records_per_file).grid(row=4, column=1, sticky="w")

        ttk.Label(f, text="Records per No-Email file:").grid(row=5, column=0, sticky="w", pady=(2, 2))
        ttk.Spinbox(f, from_=25000, to=1000000, increment=5000, width=12,
                    textvariable=self.noemail_per_file).grid(row=5, column=1, sticky="w")
        ttk.Label(f, text="(minimum 25000)",
                  foreground="#777").grid(row=5, column=2, sticky="w", padx=8)

        self.btn_step3 = ttk.Button(f, text="▶  Run email pre-filter",
                                    command=self._run_emails)
        self.btn_step3.grid(row=6, column=1, sticky="w", pady=12)

    def _manage_roles(self):
        """Editor for the reject-role list (persisted to role_blocklist.txt)."""
        win = tk.Toplevel(self)
        win.title("Role-based emails to delete")
        win.geometry("420x520")
        win.transient(self)
        ttk.Label(win, text="One role local-part per line (the part before '@').\n"
                            "These addresses are dropped (not sent to the paid "
                            "tool).", justify="left",
                  foreground="#555").pack(anchor="w", padx=12, pady=(10, 6))
        txt = tk.Text(win, wrap="none", font=("Consolas", 10))
        scroll = ttk.Scrollbar(win, command=txt.yview)
        txt.configure(yscrollcommand=scroll.set)
        txt.pack(side="left", fill="both", expand=True, padx=(12, 0), pady=6)
        scroll.pack(side="left", fill="y", pady=6)
        txt.insert("1.0", "\n".join(sorted(email_verifier.load_reject_roles())))

        btns = ttk.Frame(win)
        btns.pack(side="right", fill="y", padx=8, pady=6)

        def do_save():
            roles = {ln.strip().lower() for ln in
                     txt.get("1.0", "end").splitlines() if ln.strip()}
            email_verifier.save_reject_roles(roles)
            messagebox.showinfo("Saved", f"{len(roles)} roles saved.", parent=win)
            win.destroy()

        def do_reset():
            txt.delete("1.0", "end")
            txt.insert("1.0", "\n".join(sorted(
                email_verifier.DEFAULT_REJECT_ROLE_LOCALS)))

        ttk.Button(btns, text="Save", command=do_save).pack(fill="x", pady=2)
        ttk.Button(btns, text="Reset to defaults", command=do_reset).pack(fill="x", pady=2)
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(fill="x", pady=2)

    def _run_emails(self):
        sets = []
        if self.verify_active.get():
            sets.append(NAME_ACTIVE)
        if self.verify_inactive.get():
            sets.append(NAME_INACTIVE)
        if not sets:
            messagebox.showwarning("Nothing selected", "Pick at least one set to process.")
            return

        rpf = max(1, self.records_per_file.get())
        noemail_rpf = max(25000, self.noemail_per_file.get())   # 25k minimum
        dedupe = self.dedupe.get()
        run_dir = self.run_dir
        reject_roles = (email_verifier.load_reject_roles()
                        if self.reject_roles_enabled.get() else None)
        if reject_roles:
            self.log(f"Deleting {len(reject_roles)} role types "
                     f"(noreply@, billing@, …) — dropped, not saved.")
        self.btn_step3.configure(state="disabled")
        self.set_status("Sorting emails…")
        self._totals = {}
        self._reasons = {}
        # Snapshot everything the summary needs while we are still on the main
        # thread — Tk variables must not be read from the worker.
        self._meta = {"campaign": self.campaign.get().strip(),
                      "input": self.input_file.get().strip()}

        rows_by_set = {NAME_ACTIVE: self.rows_active,
                       NAME_INACTIVE: self.rows_inactive}
        ready_dir = {NAME_ACTIVE: os.path.join(run_dir, DIR_ACTIVE_READY),
                     NAME_INACTIVE: os.path.join(run_dir, DIR_INACTIVE_READY)}
        noemail_dir = os.path.join(run_dir, DIR_NO_EMAIL)
        ecol = self.email_col_actual

        def work():
            for set_name in sets:
                rows = rows_by_set.get(set_name, [])
                if not rows:
                    self.log(f"(no {set_name} stores, skipping)")
                    continue
                self.log(f"\n── Sorting {set_name} stores ({len(rows)} rows) ──")

                # Only ACTIVE stores without an email are kept (04); inactive
                # no-email stores are dropped. Filtered emails (junk/role/dupe)
                # are counted but NOT written to disk.
                keep_noemail = (set_name == NAME_ACTIVE)
                t = steps.sort_emails(
                    rows, ecol, ready_dir[set_name], noemail_dir, set_name,
                    records_per_file=rpf, noemail_per_file=noemail_rpf,
                    dedupe=dedupe, reject_roles=reject_roles,
                    keep_noemail=keep_noemail, log=self.log)

                self._totals[set_name] = (t["ready"], t["filtered"],
                                          t["no_email_kept"],
                                          t["credits_saved_pct"],
                                          t["no_email_dropped"])
                self._reasons[set_name] = t["reasons"]
                extra = (f", no_email(kept)={t['no_email_kept']}" if keep_noemail
                         else f", no_email(dropped)={t['no_email_dropped']}")
                self.log(f"{set_name}: ready={t['ready']}, "
                         f"filtered={t['filtered']}{extra} "
                         f"({t['credits_saved_pct']:.1f}% credits saved)")

            self._write_summary()

        self.run_worker(work, self._emails_done)

    # --------------------------------------------------------------------- #
    # Summary / stats report
    # --------------------------------------------------------------------- #

    def _write_summary(self):
        """Write 00_Summary_Report.csv — totals, what was done, what's left."""
        cs = getattr(self, "clean_stats", {}) or {}
        ws = getattr(self, "_w_stats", {}) or {}
        meta = getattr(self, "_meta", {}) or {}
        pass_label = ("Rows WITH an email" if self.pass_name == "with_email"
                      else "Rows WITHOUT an email (second pass)")
        rows = [("Metric", "Value"),
                ("Campaign", meta.get("campaign", "")),
                ("Input file", meta.get("input", "")),
                ("Website column detected", cs.get("url_column", "")),
                ("Email column detected", cs.get("email_column", "")),
                ("Columns in 01_Cleaned_Input",
                    f"{cs.get('columns_kept', '')} (all of them)"),
                ("This report covers", pass_label),
                ("Processed at", datetime.now().strftime("%Y-%m-%d %H:%M")),
                ("", ""),
                ("Original input rows", cs.get("original_rows", "")),
                ("Rows after cleaning (expanded, deduped)", cs.get("final_rows", "")),
                ("Duplicate (website,email) rows removed", cs.get("removed_duplicates", "")),
                ("", ""),
                ("Government records excluded", cs.get("excluded_government", "")),
                ("Education records excluded", cs.get("excluded_education", "")),
                ("Military records excluded", cs.get("excluded_military", "")),
                ("Research records excluded", cs.get("excluded_research", "")),
                ("Institutional records excluded", cs.get("excluded_institutional", "")),
                ("Invalid/missing domain excluded", cs.get("excluded_invalid_domain", "")),
                ("Flagged for review (kept in campaign)", cs.get("review", "")),
                ("", ""),
                ("  of which: rows WITH an email", cs.get("with_email_rows", "")),
                ("  of which: rows WITHOUT an email", cs.get("no_email_rows", "")),
                ("Rows processed in this pass",
                    len(self.clean_df) if self.clean_df is not None else ""),
                ("", ""),
                ("Unique domains in this pass", ws.get("unique_domains", "")),
                ("Domains reused from cache (no network)", ws.get("cache_hits", "")),
                ("Domains actually checked", ws.get("network_checks", "")),
                ("Active stores (checked)", getattr(self, "_w_active", "")),
                ("Inactive stores (checked)", getattr(self, "_w_inactive", "")),
                ("", "")]

        tot_ready = tot_filt = tot_noemail = 0
        for set_name in (NAME_ACTIVE, NAME_INACTIVE):
            if set_name not in self._totals:
                continue
            c, r, n, s, dropped = self._totals[set_name]
            tot_ready += c
            tot_filt += r
            tot_noemail += n
            label = "Active" if set_name == NAME_ACTIVE else "Inactive"
            rows.append((f"{label}: ready for Reoon", c))
            rows.append((f"{label}: filtered out (not saved)", r))
            if set_name == NAME_ACTIVE:
                rows.append((f"{label}: stores without email (kept)", n))
            else:
                rows.append((f"{label}: stores without email (dropped)", dropped))
            reasons = self._reasons.get(set_name, {})
            for reason, cnt in reasons.items():
                if cnt:
                    rows.append((f"{label}:   - filtered ({reason})", cnt))
            rows.append(("", ""))

        emailed = tot_ready + tot_filt
        pct = (100 * tot_filt / emailed) if emailed else 0
        rows += [
            ("TOTAL ready for Reoon (Active + Inactive)", tot_ready),
            ("TOTAL Active stores without email (kept)", tot_noemail),
            ("TOTAL filtered out (credits saved)", tot_filt),
            ("Credits saved (%)", f"{pct:.1f}%"),
        ]

        path = os.path.join(self.run_dir,
                            SUMMARY_FILENAME if self.pass_name == "with_email"
                            else SUMMARY_NO_EMAIL_FILENAME)
        try:
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(rows)
            self.log(f"\nSummary report -> {path}")
        except Exception as e:
            self.log(f"(could not write summary: {e})")
        self._summary_path = path

    def _emails_done(self):
        self.set_status("All steps complete.")
        self._finished = True
        self._clear_content()
        self.header.configure(text="✓ Pipeline complete")
        self.subhead.configure(text="Your files are organised in the campaign folder below.")
        f = self.content

        tot_ready = sum(v[0] for v in self._totals.values())
        tot_filt = sum(v[1] for v in self._totals.values())
        tot_noemail = sum(v[2] for v in self._totals.values())
        act = self._totals.get(NAME_ACTIVE, (0, 0, 0, 0, 0))
        ina = self._totals.get(NAME_INACTIVE, (0, 0, 0, 0, 0))

        n_no = len(self.df_no_email) if self.df_no_email is not None else 0
        lines = [f"Campaign folder:  {self.run_dir}",
                 "",
                 f"    {DIR_CLEANED}\\          -> cleaned input, all columns",
                 f"(1) {DIR_ACTIVE_READY}\\      -> SEND to Reoon        ({act[0]} rows)",
                 f"(2) {DIR_INACTIVE_READY}\\  -> inactive, ready       ({ina[0]} rows)",
                 f"(3) {DIR_NO_EMAIL}\\          -> Active, no email     ({tot_noemail} rows)",
                 f"    {os.path.basename(getattr(self, '_summary_path', SUMMARY_FILENAME))}"
                 f"                   -> full stats report",
                 "",
                 f"TOTAL ready for Reoon: {tot_ready}   |   filtered out (not saved): {tot_filt}",
                 "",
                 "Need emails for the 'Stores_Without_Email' files?",
                 "Use the Email Extractor (🔎 button, top-right)."]
        ttk.Label(f, text="\n".join(lines), justify="left",
                  font=("Consolas", 9)).grid(row=0, column=0, columnspan=3,
                                             sticky="w", pady=6)
        ttk.Button(f, text="📂  Open campaign folder",
                   command=lambda: os.startfile(self.run_dir)).grid(
            row=1, column=0, sticky="w", pady=6)
        ttk.Button(f, text="📄  Open summary report",
                   command=lambda: os.startfile(getattr(self, "_summary_path",
                                                        self.run_dir))).grid(
            row=1, column=1, sticky="w", pady=6, padx=8)
        ttk.Button(f, text="↺  Start a new run",
                   command=self._start_new_run).grid(row=1, column=2, sticky="w", pady=6)

        # ---- the no-email question (only after the with-email pass) -------- #
        if self.pass_name == "with_email" and n_no:
            box = ttk.LabelFrame(f, text="Rows WITHOUT an email address")
            box.grid(row=2, column=0, columnspan=3, sticky="we", pady=(14, 4))
            ttk.Label(box, justify="left", wraplength=760,
                      text=f"{n_no:,} cleaned rows have no email address. They "
                           f"were NOT processed (that is the default — they "
                           f"cost website-check time and cannot produce a Reoon "
                           f"address on their own).\n"
                           f"They are saved in {DIR_CLEANED}\\"
                           f"{CLEANED_NO_EMAIL_FILENAME}, so you can also just "
                           f"re-upload that file later."
                      ).grid(row=0, column=0, columnspan=2, sticky="w",
                             padx=8, pady=(6, 6))
            ttk.Button(box, text=f"▶  Yes — process these {n_no:,} rows now",
                       command=self._start_no_email_pass).grid(
                row=1, column=0, sticky="w", padx=8, pady=(0, 8))
            ttk.Label(box, text="(leave this alone to skip them)",
                      foreground="#777").grid(row=1, column=1, sticky="w")
            f.columnconfigure(2, weight=1)
            self.after(400, self._ask_no_email)

    def _ask_no_email(self):
        """Explicit ask after the main run. Default is NO. (Guarded by
        _finished so this deferred prompt can never pop up after you have
        already started something else.)"""
        n_no = len(self.df_no_email) if self.df_no_email is not None else 0
        if not n_no or self.pass_name != "with_email" or not self._finished:
            return
        if messagebox.askyesno(
                "Process the rows without an email?",
                f"The rows WITH an email are done.\n\n"
                f"{n_no:,} rows have NO email address. Do you want to website-"
                f"check those as well now?\n\n"
                f"Default is No — they are already saved to "
                f"{DIR_CLEANED}\\{CLEANED_NO_EMAIL_FILENAME} and can be "
                f"uploaded again later.",
                default=messagebox.NO):
            self._start_no_email_pass()

    def _start_no_email_pass(self):
        """Second, optional pass: run the parked no-email rows through Steps 2-3.
        Only Active stores survive it (into 04_Stores_Without_Email) — there is
        no email to pre-filter, so the Ready folders stay empty."""
        if self.df_no_email is None or not len(self.df_no_email):
            messagebox.showinfo("Nothing to do", "There are no no-email rows.")
            return
        self.pass_name = "no_email"
        self.clean_df = self.df_no_email
        self.df_no_email = None          # consumed — don't ask again
        self._totals, self._reasons = {}, {}
        self.rows_active, self.rows_inactive = [], []
        self._finished = False
        self.log("=" * 60)
        self.log(f"Second pass — {len(self.clean_df)} rows WITHOUT an email.")
        self.show_step2()

    def _start_new_run(self):
        self.pass_name = "with_email"
        self.df_no_email = None
        self._totals, self._reasons = {}, {}
        self._finished = False
        self.show_step1()

    # --------------------------------------------------------------------- #
    # Gate between steps (the "ask permission to continue" control)
    # --------------------------------------------------------------------- #

    def _gate(self, message, button_text, next_step):
        self._clear_content()
        f = self.content
        ttk.Label(f, text=message, font=("Segoe UI", 11)).grid(
            row=0, column=0, sticky="w", pady=(6, 10))
        ttk.Button(f, text=button_text, command=next_step).grid(
            row=1, column=0, sticky="w")


if __name__ == "__main__":
    WizardApp().mainloop()
