#!/usr/bin/env python3
"""
Split by category / industry — a small window over split_by_category.py.

Pick a finished campaign folder (or any folder of CSVs, or one CSV) and it
writes one file per category into a `By_Category` folder next to it.

Run:  python split_by_category_gui.py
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
import split_by_category as splitter

MUTED = "#666"


class SplitApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Split leads by category / industry")
        self.geometry("820x620")
        self.minsize(740, 560)

        self.q: queue.Queue = queue.Queue()
        self.target = tk.StringVar()
        self.outdir = tk.StringVar()
        self.column = tk.StringVar()
        self.first_only = tk.BooleanVar(value=False)
        self.min_rows = tk.IntVar(value=1)
        self.busy = False

        self._build_ui()
        self.after(120, self._poll)

    def _build_ui(self):
        ttk.Label(self, text="Split by category", font=("Segoe UI", 15, "bold")
                  ).pack(anchor="w", padx=16, pady=(14, 0))
        ttk.Label(self, foreground=MUTED, wraplength=770, justify="left",
                  text="One file per category. The column is found for you — "
                       "`Vertical` (BuiltWith), `categories` (Storeleads) or "
                       "`ai_industry` (AI enrichment) — or name your own below."
                  ).pack(anchor="w", padx=16, pady=(2, 10))

        f = ttk.Frame(self)
        f.pack(fill="x", padx=16)
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="CSV or folder:").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.target).grid(row=0, column=1, sticky="we", padx=4)
        ttk.Button(f, text="Folder…", command=self._pick_folder).grid(row=0, column=2)
        ttk.Button(f, text="File…", command=self._pick_file).grid(row=0, column=3, padx=3)

        ttk.Label(f, text="Output folder:").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.outdir).grid(row=1, column=1, sticky="we", padx=4)
        ttk.Button(f, text="Choose…", command=self._pick_out).grid(row=1, column=2)
        ttk.Label(f, text="(blank = By_Category next to your data)",
                  foreground=MUTED).grid(row=2, column=1, sticky="w", padx=4)

        ttk.Label(f, text="Category column:").grid(row=3, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.column, width=24).grid(row=3, column=1,
                                                              sticky="w", padx=4)
        ttk.Label(f, text="(blank = detect it)", foreground=MUTED).grid(
            row=3, column=2, columnspan=2, sticky="w")

        ttk.Checkbutton(f, text="A row listing several categories goes in the "
                               "FIRST one only (default: in every one)",
                        variable=self.first_only).grid(row=4, column=1,
                        columnspan=3, sticky="w", pady=(8, 2))
        ttk.Label(f, text="Skip categories under:").grid(row=5, column=0,
                                                         sticky="w", pady=3)
        ttk.Spinbox(f, from_=1, to=100000, width=10, textvariable=self.min_rows
                    ).grid(row=5, column=1, sticky="w", padx=4)
        ttk.Label(f, text="rows — keeps you from getting hundreds of tiny files",
                  foreground=MUTED).grid(row=5, column=2, columnspan=2, sticky="w")

        self.btn = ttk.Button(self, text="▶  Split", command=self._run)
        self.btn.pack(anchor="w", padx=16, pady=10)

        box = ttk.LabelFrame(self, text="Result")
        box.pack(fill="both", expand=True, padx=16, pady=(0, 6))
        self.logbox = tk.Text(box, height=16, wrap="word", state="disabled",
                              font=("Consolas", 9), background="#101418",
                              foreground="#d6dde6")
        sc = ttk.Scrollbar(box, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sc.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        sc.pack(side="right", fill="y")

        self.status = ttk.Label(self, text="Ready.", foreground="#333")
        self.status.pack(anchor="w", padx=16, pady=(0, 12))

    # ---------------------------------------------------------------- helpers
    def log(self, msg):
        self.q.put(("log", str(msg)))

    def _poll(self):
        while True:
            try:
                kind, payload = self.q.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.logbox.configure(state="normal")
                self.logbox.insert("end", payload + "\n")
                self.logbox.see("end")
                self.logbox.configure(state="disabled")
            elif kind == "done":
                self.busy = False
                self.btn.configure(state="normal")
                self.status.configure(text=payload)
            elif kind == "error":
                self.busy = False
                self.btn.configure(state="normal")
                self.status.configure(text="Failed.")
                messagebox.showerror("Split failed", payload)
        self.after(150, self._poll)

    def _pick_folder(self):
        d = filedialog.askdirectory(title="Folder of processed CSVs")
        if d:
            self.target.set(d)

    def _pick_file(self):
        p = filedialog.askopenfilename(title="Processed CSV",
                                       filetypes=[("CSV files", "*.csv")])
        if p:
            self.target.set(p)

    def _pick_out(self):
        d = filedialog.askdirectory(title="Where the category files go")
        if d:
            self.outdir.set(d)

    def _run(self):
        target = self.target.get().strip()
        if not target or not os.path.exists(target):
            messagebox.showwarning("Pick your data", "Choose a CSV or a folder.")
            return
        if self.busy:
            return
        self.busy = True
        self.btn.configure(state="disabled")
        self.status.configure(text="Splitting…")
        self.logbox.configure(state="normal")
        self.logbox.delete("1.0", "end")
        self.logbox.configure(state="disabled")

        outdir = self.outdir.get().strip() or None
        column = self.column.get().strip() or None
        first_only = self.first_only.get()
        min_rows = max(1, self.min_rows.get())

        def work():
            try:
                res = splitter.split(target, outdir, column, first_only,
                                     min_rows, log=self.log)
                self.q.put(("done", f"Done — {len(res['categories'])} categories, "
                                    f"{res['rows_out']:,} rows written."))
                self.q.put(("log", ""))
                self.q.put(("log", f"Open: {res['out_dir']}"))
            except Exception:
                self.q.put(("error", traceback.format_exc()))

        threading.Thread(target=work, daemon=True).start()


if __name__ == "__main__":
    SplitApp().mainloop()
