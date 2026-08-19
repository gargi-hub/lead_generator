#!/usr/bin/env python3
"""
App-store record filter — GUI.

Pick a folder, click Scan. It walks every subfolder, scans every CSV and Excel
file (all worksheets), and writes ONE new CSV containing only the rows that have
an Android app id and/or an iOS app id (the `android_app_id` / `ios_app_id`
fields). All original columns are kept. Built to handle hundreds of files and
100+ MB CSVs (streamed, low memory).

Run:  python app_filter_gui.py     (or launch it from launcher.py)
"""

from __future__ import annotations

import os
import queue
import threading

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import app_filter_core as core

MUTED = "#666"
OK_GREEN, WARN_RED, ACCENT = "#127a29", "#a00", "#1a4d8f"


class AppFilterGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Filter records that have a mobile app")
        self.geometry("760x620")
        self.minsize(700, 560)

        self.folder = tk.StringVar()
        self.output = tk.StringVar()
        self.android_field = tk.StringVar(value=core.DEFAULT_ANDROID_FIELD)
        self.ios_field = tk.StringVar(value=core.DEFAULT_IOS_FIELD)
        self.add_source = tk.BooleanVar(value=True)
        # "final" = website + app id + email, one row per unique email.
        # "full"  = every original column for each app-having row.
        self.mode = tk.StringVar(value="final")

        self._msgq: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._cancel = threading.Event()

        self._build_ui()
        self.after(120, self._drain_queue)

    # --------------------------------------------------------------- UI ---- #
    def _build_ui(self):
        ttk.Label(self, text="Find records that have a mobile app",
                  font=("Segoe UI", 17, "bold"), foreground=ACCENT).pack(
            anchor="w", padx=20, pady=(16, 0))
        ttk.Label(self, text="Scans every CSV and Excel file in the folder and "
                             "its subfolders (all worksheets), and keeps only "
                             "rows where android_app_id or ios_app_id has a "
                             "value. All columns are preserved.",
                  foreground=MUTED, wraplength=700, justify="left").pack(
            anchor="w", padx=20, pady=(2, 12))

        form = ttk.Frame(self)
        form.pack(fill="x", padx=20)
        form.columnconfigure(1, weight=1)

        # folder
        ttk.Label(form, text="Folder to scan:").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(form, textvariable=self.folder).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(form, text="Choose…", command=self._pick_folder).grid(row=0, column=2)

        # output
        ttk.Label(form, text="Save results to:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(form, textvariable=self.output).grid(row=1, column=1, sticky="ew", padx=6)
        ttk.Button(form, text="Save as…", command=self._pick_output).grid(row=1, column=2)

        # field names
        fields = ttk.LabelFrame(self, text="  Field names (case-insensitive)  ")
        fields.pack(fill="x", padx=20, pady=(12, 4))
        fr = ttk.Frame(fields)
        fr.pack(fill="x", padx=8, pady=6)
        ttk.Label(fr, text="Android field:").grid(row=0, column=0, sticky="w")
        ttk.Entry(fr, textvariable=self.android_field, width=22).grid(
            row=0, column=1, padx=(6, 18))
        ttk.Label(fr, text="iOS field:").grid(row=0, column=2, sticky="w")
        ttk.Entry(fr, textvariable=self.ios_field, width=22).grid(
            row=0, column=3, padx=6)
        ttk.Checkbutton(fields, text="Add a 'source_file' column so you can see "
                                     "which file each record came from "
                                     "(full-columns mode only)",
                        variable=self.add_source).pack(anchor="w", padx=10, pady=(0, 8))

        # output mode
        mode = ttk.LabelFrame(self, text="  What to write  ")
        mode.pack(fill="x", padx=20, pady=(8, 4))
        ttk.Radiobutton(
            mode, variable=self.mode, value="final",
            text="Final list — website, android_app_id, ios_app_id, email · "
                 "one row per UNIQUE email (needs an app id AND an email)",
            command=self._sync_output_name).pack(anchor="w", padx=10, pady=(6, 0))
        ttk.Radiobutton(
            mode, variable=self.mode, value="full",
            text="Full columns — keep every original column for each row that "
                 "has an app id",
            command=self._sync_output_name).pack(anchor="w", padx=10, pady=(0, 6))

        # actions
        act = ttk.Frame(self)
        act.pack(fill="x", padx=20, pady=(6, 4))
        self.scan_btn = ttk.Button(act, text="Scan  ▶", command=self._start)
        self.scan_btn.pack(side="left")
        self.cancel_btn = ttk.Button(act, text="Cancel", command=self._request_cancel,
                                     state="disabled")
        self.cancel_btn.pack(side="left", padx=8)
        self.open_btn = ttk.Button(act, text="Open output folder",
                                   command=self._open_output_dir, state="disabled")
        self.open_btn.pack(side="right")

        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", padx=20, pady=(4, 2))
        self.status = ttk.Label(self, text="Ready.", foreground=MUTED)
        self.status.pack(anchor="w", padx=20)

        # log
        logf = ttk.LabelFrame(self, text="  Log  ")
        logf.pack(fill="both", expand=True, padx=20, pady=(8, 14))
        self.log = tk.Text(logf, height=12, wrap="word", state="disabled",
                           font=("Consolas", 9))
        sb = ttk.Scrollbar(logf, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)

    # ------------------------------------------------------------ pickers -- #
    def _default_name(self) -> str:
        return ("final_unique_emails.csv" if self.mode.get() == "final"
                else "records_with_app.csv")

    def _sync_output_name(self):
        """Keep the output filename in step with the chosen mode, but only while
        it's still one of our defaults (don't clobber a name the user typed)."""
        cur = self.output.get().strip()
        base = os.path.basename(cur)
        if not cur or base in ("final_unique_emails.csv", "records_with_app.csv"):
            folder = self.folder.get().strip()
            new = self._default_name()
            self.output.set(os.path.join(folder, new) if folder else new)

    def _pick_folder(self):
        d = filedialog.askdirectory(title="Choose the folder to scan")
        if d:
            self.folder.set(d)
            if not self.output.get():
                self.output.set(os.path.join(d, self._default_name()))

    def _pick_output(self):
        f = filedialog.asksaveasfilename(
            title="Save matching records as…", defaultextension=".csv",
            initialfile=self._default_name(),
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if f:
            self.output.set(f)

    # -------------------------------------------------------------- run ---- #
    def _start(self):
        folder = self.folder.get().strip()
        output = self.output.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showwarning("Pick a folder", "Choose a valid folder to scan.")
            return
        if not output:
            output = os.path.join(folder, self._default_name())
            self.output.set(output)
        if os.path.abspath(output).lower().startswith(os.path.abspath(folder).lower()) \
                and output.lower().endswith(".csv"):
            # writing inside the scanned folder is fine, but warn if it would be
            # re-scanned on a second run (it has app columns).
            pass
        if os.path.exists(output) and not messagebox.askyesno(
                "Overwrite?", f"{output}\n\nalready exists. Overwrite it?"):
            return

        self._cancel.clear()
        self._set_running(True)
        self._clear_log()
        self._log(f"Scanning: {folder}\nOutput:   {output}\n")

        args = dict(folder=folder, output_path=output, mode=self.mode.get(),
                    android_field=self.android_field.get().strip() or core.DEFAULT_ANDROID_FIELD,
                    ios_field=self.ios_field.get().strip() or core.DEFAULT_IOS_FIELD,
                    add_source_column=self.add_source.get())
        self._worker = threading.Thread(target=self._run_scan, kwargs=args, daemon=True)
        self._worker.start()

    def _run_scan(self, **kwargs):
        try:
            folder = kwargs.pop("folder")
            output_path = kwargs.pop("output_path")
            mode = kwargs.pop("mode")
            add_source = kwargs.pop("add_source_column")
            common = dict(
                log=lambda m: self._msgq.put(("log", m)),
                progress_cb=lambda done, total, matched, cur:
                    self._msgq.put(("progress", (done, total, matched, cur))),
                should_cancel=self._cancel.is_set)
            if mode == "final":
                stats = core.scan_folder_final(folder, output_path, **kwargs, **common)
            else:
                stats = core.scan_folder(folder, output_path,
                                         add_source_column=add_source,
                                         **kwargs, **common)
            self._msgq.put(("done", stats))
        except Exception as e:  # pragma: no cover
            self._msgq.put(("error", f"{type(e).__name__}: {e}"))

    def _request_cancel(self):
        self._cancel.set()
        self.status.configure(text="Cancelling…")

    # ------------------------------------------------------- UI plumbing --- #
    def _drain_queue(self):
        try:
            while True:
                kind, payload = self._msgq.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "progress":
                    done, total, matched, cur = payload
                    if total:
                        self.progress.configure(maximum=total, value=done)
                    self.status.configure(
                        text=f"{done}/{total} files · {matched:,} records with an app · {cur}")
                elif kind == "done":
                    self._finish(payload)
                elif kind == "error":
                    self._log("\nERROR: " + payload)
                    self.status.configure(text="Failed.", foreground=WARN_RED)
                    self._set_running(False)
        except queue.Empty:
            pass
        self.after(120, self._drain_queue)

    def _finish(self, stats):
        self._set_running(False)
        if stats.get("cancelled"):
            self.status.configure(text="Cancelled — partial output written.",
                                  foreground=WARN_RED)
        else:
            self.progress.configure(value=self.progress["maximum"])
            noun = ("unique emails" if self.mode.get() == "final"
                    else "records with an app")
            self.status.configure(
                text=f"✓ {stats['rows_matched']:,} {noun} "
                     f"from {stats['files_scanned']} table(s) "
                     f"({stats['files_skipped']} skipped).",
                foreground=OK_GREEN)
        self.open_btn.configure(state="normal")

    def _set_running(self, running: bool):
        self.scan_btn.configure(state="disabled" if running else "normal")
        self.cancel_btn.configure(state="normal" if running else "disabled")
        if running:
            self.open_btn.configure(state="disabled")

    def _open_output_dir(self):
        out = self.output.get().strip()
        d = os.path.dirname(os.path.abspath(out)) if out else ""
        if d and os.path.isdir(d):
            try:
                os.startfile(d)
            except Exception:
                messagebox.showinfo("Output folder", d)

    def _clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _log(self, msg: str):
        self.log.configure(state="normal")
        self.log.insert("end", msg + ("" if msg.endswith("\n") else "\n"))
        self.log.see("end")
        self.log.configure(state="disabled")


def main():
    AppFilterGUI().mainloop()


if __name__ == "__main__":
    main()
