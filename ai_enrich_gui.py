#!/usr/bin/env python3
"""
AI Sales-Intelligence Enrichment — friendly GUI (Phase 2).

Point it at your final Reoon data and it adds the ai_* personalization columns
(subject lines, opening line, industry, platform, suggested services, …).

Two ways to enrich — pick with the toggle at the top:
  • CSV file      — choose a CSV, get a new enriched CSV.  (the easy default)
  • Google Sheet  — enrich a sheet in place (needs a creds.json service account).

Pure-standard-library Tkinter UI (matches the other tools in this project).
The OpenAI key is read from the .env file next to this script — there's a live
"key detected / not set" indicator and an "Open .env" button so you never have to
hunt for the file.

Run:  python ai_enrich_gui.py     (or double-click  Start AI Enrichment.bat)
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ai_enrich_core as core
import ai_enrich_csv
import ai_enrich_sheet

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(_THIS_DIR, ".env")
PLACEHOLDER_KEY = "sk-your-openai-key-here"

# Colours / fonts — kept in step with email_extractor_gui.py & verifier_gui.py.
LOG_BG, LOG_FG = "#101418", "#d6dde6"
MUTED = "#666"
OK_GREEN, WARN_RED = "#127a29", "#a00"


def _reload_env() -> None:
    """Re-read .env so edits made while the window is open take effect."""
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_PATH, override=True)
    except Exception:
        pass


def _key_is_set() -> bool:
    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    return bool(key) and key != PLACEHOLDER_KEY


def _count_csv_rows(path: str) -> int:
    """Fast data-row count (total lines minus the header). Best-effort."""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="ignore") as f:
            n = sum(1 for _ in f)
        return max(0, n - 1)
    except Exception:
        return 0


def _default_output_for(input_path: str) -> str:
    d = os.path.dirname(os.path.abspath(input_path))
    stem = os.path.splitext(os.path.basename(input_path))[0]
    return os.path.join(d, f"{stem}_ai_enriched.csv")


class EnrichApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("AI Sales-Intelligence Enrichment")
        self.geometry("900x780")
        self.minsize(820, 720)

        self.q: queue.Queue = queue.Queue()
        self.busy = False

        # shared / mode
        self.mode = tk.StringVar(value="csv")          # "csv" | "sheet"
        self.model = tk.StringVar(value=core.env_model())
        self.workers = tk.IntVar(value=core.env_workers())
        self.limit = tk.IntVar(value=0)
        self.mock = tk.BooleanVar(value=False)

        # CSV mode
        self.input_file = tk.StringVar()
        self.output_file = tk.StringVar()
        self.row_hint = tk.StringVar(value="")

        # Sheet mode
        self.sheet_url = tk.StringVar()
        self.worksheet = tk.StringVar()
        self.service_account = tk.StringVar(value=core.env_service_account())

        _reload_env()
        self._build_ui()
        self._sync_mode()
        self._refresh_key_status()
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        ttk.Label(self, text="AI Sales-Intelligence Enrichment",
                  font=("Segoe UI", 16, "bold")).pack(anchor="w", padx=16, pady=(14, 0))
        ttk.Label(self, text="Adds AI personalization columns (subject lines, opening "
                             "line, industry, platform, suggested services…) to your "
                             "final Reoon data.", foreground=MUTED,
                  wraplength=850, justify="left").pack(anchor="w", padx=16, pady=(0, 6))

        # ---- API key status bar ------------------------------------------ #
        keybar = ttk.Frame(self)
        keybar.pack(fill="x", padx=16, pady=(0, 6))
        self.key_label = ttk.Label(keybar, text="Checking key…")
        self.key_label.pack(side="left")
        ttk.Button(keybar, text="Open .env", command=self._open_env).pack(side="right")
        ttk.Button(keybar, text="Re-check", command=self._refresh_key_status).pack(
            side="right", padx=6)

        # ---- mode toggle -------------------------------------------------- #
        modebar = ttk.LabelFrame(self, text="What do you want to enrich?")
        modebar.pack(fill="x", padx=16, pady=(2, 6))
        ttk.Radiobutton(modebar, text="📄  A CSV file  (recommended)",
                        variable=self.mode, value="csv",
                        command=self._sync_mode).pack(side="left", padx=10, pady=6)
        ttk.Radiobutton(modebar, text="🟩  A Google Sheet (in place)",
                        variable=self.mode, value="sheet",
                        command=self._sync_mode).pack(side="left", padx=10, pady=6)

        # container the CSV / Sheet frames swap inside (keeps pack order stable)
        self.body = ttk.Frame(self)
        self.body.pack(fill="x", padx=16, pady=(0, 0))

        # ---- CSV frame ---------------------------------------------------- #
        self.csv_frame = ttk.LabelFrame(self.body, text="CSV file")
        cf = ttk.Frame(self.csv_frame)
        cf.pack(fill="x", padx=6, pady=4)
        cf.columnconfigure(1, weight=1)
        ttk.Label(cf, text="Input CSV:").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Entry(cf, textvariable=self.input_file).grid(row=0, column=1, sticky="we")
        ttk.Button(cf, text="Browse…", command=self._pick_input).grid(row=0, column=2, padx=4)
        ttk.Label(cf, text="Output CSV:").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(cf, textvariable=self.output_file).grid(row=1, column=1, sticky="we")
        ttk.Button(cf, text="Browse…", command=self._pick_output).grid(row=1, column=2, padx=4)
        ttk.Label(cf, textvariable=self.row_hint, foreground=MUTED).grid(
            row=2, column=1, sticky="w")

        # ---- Sheet frame -------------------------------------------------- #
        self.sheet_frame = ttk.LabelFrame(self.body, text="Google Sheet")
        sf = ttk.Frame(self.sheet_frame)
        sf.pack(fill="x", padx=6, pady=4)
        sf.columnconfigure(1, weight=1)
        ttk.Label(sf, text="Sheet URL:").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Entry(sf, textvariable=self.sheet_url).grid(
            row=0, column=1, columnspan=2, sticky="we")
        ttk.Label(sf, text="Worksheet/tab:").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(sf, textvariable=self.worksheet, width=24).grid(row=1, column=1, sticky="w")
        ttk.Label(sf, text="(blank = first tab)", foreground=MUTED).grid(
            row=1, column=2, sticky="w")
        ttk.Label(sf, text="Service account:").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(sf, textvariable=self.service_account).grid(row=2, column=1, sticky="we")
        ttk.Button(sf, text="Browse…", command=self._pick_creds).grid(row=2, column=2, padx=4)
        ttk.Label(sf, text="One-time setup: create a Google service account, enable the "
                           "Sheets API, save its JSON key as creds.json, and share the "
                           "sheet with the account's email (Editor). See the README.",
                  foreground=MUTED, wraplength=820, justify="left").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(4, 2))

        # ---- shared options ---------------------------------------------- #
        opt = ttk.LabelFrame(self, text="Options")
        opt.pack(fill="x", padx=16, pady=(2, 6))
        of = ttk.Frame(opt)
        of.pack(fill="x", padx=6, pady=4)
        ttk.Label(of, text="Model:").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Combobox(of, textvariable=self.model, width=18,
                     values=["gpt-4o-mini", "gpt-4o", "gpt-5-mini", "gpt-5"]).grid(
            row=0, column=1, sticky="w")
        ttk.Label(of, text="(reasoning task — gpt-4o+ recommended; gpt-4o-mini is "
                           "cheaper but weaker. You can type any model id.)",
                  foreground=MUTED).grid(row=0, column=2, sticky="w", padx=8)
        ttk.Label(of, text="Parallel requests:").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Spinbox(of, from_=1, to=32, width=8, textvariable=self.workers).grid(
            row=1, column=1, sticky="w")
        ttk.Label(of, text="Row limit:").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Spinbox(of, from_=0, to=1_000_000, width=8, textvariable=self.limit).grid(
            row=2, column=1, sticky="w")
        ttk.Label(of, text="(0 = all rows; set e.g. 20 for a small first run)",
                  foreground=MUTED).grid(row=2, column=2, sticky="w", padx=8)
        ttk.Checkbutton(of, text="Test mode — offline mock model, no API key used, "
                                 "costs $0 (preview the columns first)",
                        variable=self.mock).grid(row=3, column=0, columnspan=3,
                                                 sticky="w", pady=(6, 2))

        # ---- run button --------------------------------------------------- #
        runbar = ttk.Frame(self)
        runbar.pack(fill="x", padx=16, pady=(2, 4))
        self.btn_run = ttk.Button(runbar, text="▶  Start enrichment", command=self._run)
        self.btn_run.pack(side="left")
        ttk.Label(runbar, text="Resumable — rows already done (ai_status = ok) are "
                               "skipped and never billed twice.",
                  foreground=MUTED).pack(side="left", padx=10)

        # ---- log + progress ---------------------------------------------- #
        bottom = ttk.LabelFrame(self, text="Progress log")
        bottom.pack(fill="both", expand=True, padx=16, pady=(4, 4))
        self.logbox = tk.Text(bottom, height=10, wrap="word", state="disabled",
                              font=("Consolas", 9), background=LOG_BG, foreground=LOG_FG)
        scroll = ttk.Scrollbar(bottom, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=scroll.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", padx=16, pady=(0, 2))
        self.statusline = ttk.Label(self, text="Ready.", foreground="#333")
        self.statusline.pack(anchor="w", padx=16, pady=(0, 10))

    # --------------------------------------------------------------- mode
    def _sync_mode(self):
        if self.mode.get() == "csv":
            self.sheet_frame.pack_forget()
            self.csv_frame.pack(fill="x", pady=(2, 4))
        else:
            self.csv_frame.pack_forget()
            self.sheet_frame.pack(fill="x", pady=(2, 4))

    # --------------------------------------------------------------- key
    def _refresh_key_status(self):
        _reload_env()
        if _key_is_set():
            self.key_label.configure(text="✓  OpenAI key detected in .env",
                                     foreground=OK_GREEN)
        else:
            self.key_label.configure(
                text="✗  No OpenAI key set — open .env and paste your key "
                     "(or use Test mode). ", foreground=WARN_RED)

    def _open_env(self):
        if not os.path.isfile(ENV_PATH):
            # create it from the example so there's always something to edit
            example = os.path.join(_THIS_DIR, ".env.example")
            try:
                if os.path.isfile(example):
                    with open(example, encoding="utf-8") as a, \
                            open(ENV_PATH, "w", encoding="utf-8") as b:
                        b.write(a.read())
            except Exception as e:
                messagebox.showerror("Could not create .env", str(e))
                return
        try:
            os.startfile(ENV_PATH)   # noqa: mac/linux fall through to except
        except Exception:
            messagebox.showinfo("Open .env", f"Edit this file and paste your key:\n\n"
                                              f"{ENV_PATH}")

    # --------------------------------------------------------------- pickers
    def _pick_input(self):
        path = filedialog.askopenfilename(
            title="Select input CSV (your final Reoon data)",
            filetypes=[("CSV files", "*.csv"), ("All", "*.*")])
        if path:
            self.input_file.set(path)
            if not self.output_file.get():
                self.output_file.set(_default_output_for(path))
            n = _count_csv_rows(path)
            est = core.estimate_cost(n, self.model.get())
            self.row_hint.set(f"{n:,} rows  ·  est. ${est:,.2f} at "
                              f"{self.model.get()} (real run)")

    def _pick_output(self):
        path = filedialog.asksaveasfilename(
            title="Save enriched CSV as…", defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")])
        if path:
            self.output_file.set(path)

    def _pick_creds(self):
        path = filedialog.askopenfilename(
            title="Select Google service-account JSON",
            filetypes=[("JSON files", "*.json"), ("All", "*.*")])
        if path:
            self.service_account.set(path)

    # ---------------------------------------------------------- log / queue
    def log(self, msg):
        self.q.put(("log", str(msg)))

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
                    self.btn_run.configure(state="normal")
                    item[1]()
                elif kind == "error":
                    self.busy = False
                    self.btn_run.configure(state="normal")
                    messagebox.showerror("Error", item[1])
                    self.set_status("Error — see log.")
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------ validation
    def _validate(self):
        mock = self.mock.get()
        if not mock and not _key_is_set():
            messagebox.showwarning(
                "No API key", "No OpenAI key is set.\n\nEither click 'Open .env' and "
                "paste your key, or tick 'Test mode' to preview with no key/cost.")
            return None
        if self.mode.get() == "csv":
            inp = self.input_file.get().strip()
            out = self.output_file.get().strip()
            if not inp or not os.path.isfile(inp):
                messagebox.showwarning("Missing input", "Please choose a valid input CSV.")
                return None
            if not out:
                messagebox.showwarning("Missing output", "Please choose where to save "
                                                          "the enriched CSV.")
                return None
            return ("csv", inp, out)
        else:
            url = self.sheet_url.get().strip()
            if not url:
                messagebox.showwarning("Missing URL", "Please paste the Google Sheet URL.")
                return None
            creds = self.service_account.get().strip()
            if not mock and not os.path.isfile(creds):
                messagebox.showwarning(
                    "Service account not found",
                    f"Could not find the service-account JSON:\n{creds}\n\n"
                    "See the README for the one-time Google setup.")
                return None
            return ("sheet", url, creds)

    # ------------------------------------------------------------------ run
    def _run(self):
        if self.busy:
            return
        v = self._validate()
        if not v:
            return
        mock = self.mock.get()
        limit = max(0, self.limit.get())

        # cost confirmation for real runs
        if not mock:
            if v[0] == "csv":
                n = _count_csv_rows(v[1])
                if limit:
                    n = min(n, limit)
                est = core.estimate_cost(n, self.model.get())
                msg = (f"About to enrich up to {n:,} rows with {self.model.get()}.\n\n"
                       f"Estimated cost: ${est:,.2f}\n"
                       f"(already-done rows are skipped, so the real cost is usually "
                       f"lower.)\n\nProceed?")
            else:
                msg = (f"About to enrich your Google Sheet with {self.model.get()}"
                       f"{f' (first {limit} rows)' if limit else ''}.\n\n"
                       f"This writes the ai_* columns straight into the sheet.\n\n"
                       f"Proceed?")
            if not messagebox.askyesno("Confirm run", msg):
                return

        self.busy = True
        self.btn_run.configure(state="disabled")
        self.progress.configure(value=0)
        self.set_status("Working…")
        self.log("=" * 64)

        model = self.model.get()
        workers = max(1, self.workers.get())

        def cb(done, total):
            self.q.put(("progress", done, total))
            self.set_status(f"Enriched {done}/{total} rows…")

        if v[0] == "csv":
            _, inp, out = v
            self.log(f"[CSV] {inp}\n   -> {out}")

            def work():
                try:
                    summary = ai_enrich_csv.run(
                        inp, out, model=model, workers=workers,
                        limit=limit or None, mock=mock, log=self.log, progress_cb=cb)
                    self.q.put(("done", lambda: self._csv_done(out, summary)))
                except Exception:
                    self.q.put(("error", traceback.format_exc()))
        else:
            _, url, creds = v
            self.log(f"[Sheet] {url}")

            def work():
                try:
                    summary = ai_enrich_sheet.run(
                        url, worksheet=self.worksheet.get().strip() or None,
                        service_account_file=creds, model=model, workers=workers,
                        limit=limit or None, mock=mock, log=self.log, progress_cb=cb)
                    self.q.put(("done", lambda: self._sheet_done(summary)))
                except Exception:
                    self.q.put(("error", traceback.format_exc()))

        threading.Thread(target=work, daemon=True).start()

    def _csv_done(self, out, summary):
        ok = summary.get("ok", 0)
        errs = summary.get("errors", 0)
        total = summary.get("total", 0)
        self.set_status(f"Complete — {ok}/{total} enriched, {errs} error/skip.")
        self.log(f"Saved -> {out}")
        if messagebox.askyesno(
                "Done", f"Enrichment complete.\n\n"
                        f"Rows in file : {total}\n"
                        f"Enriched ok  : {ok}\n"
                        f"Error / skip : {errs}\n\n"
                        f"Open the output folder?"):
            try:
                os.startfile(os.path.dirname(os.path.abspath(out)))
            except Exception:
                pass

    def _sheet_done(self, summary):
        enriched = summary.get("enriched", 0)
        total = summary.get("total", 0)
        self.set_status(f"Complete — enriched {enriched} of {total} rows into the sheet.")
        messagebox.showinfo("Done", f"Enrichment complete.\n\n"
                                    f"Rows in sheet : {total}\n"
                                    f"Enriched now  : {enriched}\n\n"
                                    f"The ai_* columns are now in your Google Sheet.")


def main():
    EnrichApp().mainloop()


if __name__ == "__main__":
    main()
