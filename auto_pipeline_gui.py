#!/usr/bin/env python3
"""
Unattended mode — one window, one folder, no further clicks.

Pick a folder of CSVs and press start. It runs cleanup, the website check, the
email pre-filter and the email crawl for every file it finds, one after another,
and keeps going on its own. Close this window whenever you like: the work runs
in its own detached process and carries on.

The engine is auto_pipeline.py — this is just the front for it.

Run:  python auto_pipeline_gui.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auto_pipeline as auto
import autostart

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
MUTED = "#666"
OK_GREEN = "#127a29"


class AutoApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Unattended run — whole folder, no supervision")
        self.geometry("900x680")
        self.minsize(820, 620)

        self.folder = tk.StringVar()
        self.outdir = tk.StringVar()
        self.workers = tk.IntVar(value=auto.DEFAULT_WORKERS)
        self.rest_minutes = tk.DoubleVar(value=auto.DEFAULT_REST_MINUTES)
        # Queue the no-email stores for the separate extractor. Crawling is
        # NOT part of a run any more — see auto_pipeline.py's header for why.
        self.queue_extraction = tk.BooleanVar(value=True)
        self.autostart_on = tk.BooleanVar(
            value=autostart.enabled(auto.AUTOSTART_TASK))
        self.status_text = tk.StringVar(value="Pick a folder to begin.")
        self.file_count = tk.StringVar(value="")

        self._build_ui()
        self._tick()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        ttk.Label(self, text="Unattended run", font=("Segoe UI", 16, "bold")).pack(
            anchor="w", padx=16, pady=(14, 0))
        ttk.Label(self, foreground=MUTED, wraplength=850, justify="left",
                  text="Choose a folder. Every CSV inside it (subfolders "
                       "included) goes through the whole pipeline by itself — "
                       "clean → website check → email pre-filter → crawl the "
                       "sites that had no email. Each file gets its own "
                       "campaign folder. You do not have to click anything "
                       "again, and you can close this window."
                  ).pack(anchor="w", padx=16, pady=(2, 10))

        f = ttk.LabelFrame(self, text="What to process")
        f.pack(fill="x", padx=16, pady=4)
        g = ttk.Frame(f)
        g.pack(fill="x", padx=8, pady=8)
        g.columnconfigure(1, weight=1)

        ttk.Label(g, text="Folder:").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Entry(g, textvariable=self.folder).grid(row=0, column=1, sticky="we", padx=4)
        ttk.Button(g, text="Choose…", command=self._pick_folder).grid(row=0, column=2)
        ttk.Label(g, textvariable=self.file_count, foreground=OK_GREEN).grid(
            row=1, column=1, sticky="w", padx=4)

        ttk.Label(g, text="Output folder:").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(g, textvariable=self.outdir).grid(row=2, column=1, sticky="we", padx=4)
        ttk.Button(g, text="Choose…", command=self._pick_outdir).grid(row=2, column=2)
        ttk.Label(g, text="(blank = a 'Processed' folder inside the one above)",
                  foreground=MUTED).grid(row=3, column=1, sticky="w", padx=4)

        o = ttk.LabelFrame(self, text="How hard to push the machine")
        o.pack(fill="x", padx=16, pady=6)
        og = ttk.Frame(o)
        og.pack(fill="x", padx=8, pady=8)
        ttk.Label(og, text="Parallel workers:").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(og, from_=1, to=100, width=8,
                    textvariable=self.workers).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(og, text="lower = gentler on the network",
                  foreground=MUTED).grid(row=0, column=2, sticky="w")

        ttk.Label(og, text="Rest between files:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Spinbox(og, from_=0, to=120, increment=1, width=8,
                    textvariable=self.rest_minutes).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(og, text="minutes — a breather so the machine stays usable "
                           "(0 = none)", foreground=MUTED).grid(
            row=1, column=2, sticky="w")

        ttk.Checkbutton(og, text="Hand the Active stores that have no email to "
                                 "the email extractor (it crawls them "
                                 "separately, so this run does not wait)",
                        variable=self.queue_extraction).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(8, 2))
        ttk.Label(og, text="Their addresses still land in "
                           "02_Active_Ready_For_Reoon — just later. "
                           "Start the extractor with:  extract_queue.py run",
                  foreground=MUTED).grid(row=3, column=0, columnspan=3,
                                         sticky="w", padx=(22, 0))
        ttk.Checkbutton(og, text="Carry on automatically after a Windows "
                                 "restart (resumes at logon)",
                        variable=self.autostart_on,
                        command=self._toggle_autostart).grid(
            row=4, column=0, columnspan=3, sticky="w", pady=2)

        b = ttk.Frame(self)
        b.pack(fill="x", padx=16, pady=8)
        self.btn_start = ttk.Button(b, text="▶  Start (or resume)",
                                    command=self._start)
        self.btn_start.pack(side="left")
        ttk.Button(b, text="■  Stop after current file", command=self._stop).pack(
            side="left", padx=8)
        ttk.Button(b, text="↻  Resume everything unfinished",
                   command=self._resume_all).pack(side="left")
        ttk.Button(b, text="📂  Open output", command=self._open_output).pack(
            side="right")
        ttk.Button(b, text="📄  Open log", command=self._open_log).pack(
            side="right", padx=6)

        # ---- the "is it actually running?" banner ------------------------ #
        # It checks the process id, not just the state file: a run killed by a
        # power cut leaves "running" behind, and that must not read as alive.
        banner = ttk.Frame(self)
        banner.pack(fill="x", padx=16, pady=(2, 0))
        self.live_dot = tk.Label(banner, text="●", font=("Segoe UI", 14),
                                 foreground="#999")
        self.live_dot.pack(side="left")
        self.live_label = ttk.Label(banner, text="Not running.",
                                    font=("Segoe UI", 10, "bold"))
        self.live_label.pack(side="left", padx=(4, 0))
        self.live_detail = ttk.Label(banner, text="", foreground=MUTED)
        self.live_detail.pack(side="left", padx=10)

        s = ttk.LabelFrame(self, text="Progress")
        s.pack(fill="both", expand=True, padx=16, pady=(4, 6))
        cols = ("file", "state", "ready", "found", "took")
        self.tree = ttk.Treeview(s, columns=cols, show="headings", height=12)
        for c, w, txt in (("file", 340, "File"), ("state", 90, "State"),
                          ("ready", 90, "Ready"), ("found", 90, "Queued"),
                          ("took", 90, "Seconds")):
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=6, pady=6)

        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", padx=16, pady=(0, 2))
        ttk.Label(self, textvariable=self.status_text, foreground="#333").pack(
            anchor="w", padx=16, pady=(0, 12))

    # ------------------------------------------------------------- actions
    def _pick_folder(self):
        d = filedialog.askdirectory(title="Folder of CSVs to process")
        if not d:
            return
        self.folder.set(d)
        try:
            n = len(auto.find_csvs(d))
            self.file_count.set(f"{n} CSV file(s) found (subfolders included)")
        except Exception:
            self.file_count.set("")

    def _pick_outdir(self):
        d = filedialog.askdirectory(title="Where campaign folders are written")
        if d:
            self.outdir.set(d)

    def _output_root(self):
        out = self.outdir.get().strip()
        if out:
            return os.path.abspath(out)
        folder = self.folder.get().strip()
        return os.path.join(os.path.abspath(folder), "Processed") if folder else ""

    def _start(self):
        folder = self.folder.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showwarning("Pick a folder", "Choose a valid folder first.")
            return
        files = auto.find_csvs(folder)
        if not files:
            messagebox.showinfo("Nothing to do", "No CSV files found in there.")
            return
        root = self._output_root()
        if not messagebox.askyesno(
                "Start unattended run",
                f"{len(files)} CSV file(s) will be processed one after another.\n\n"
                f"Output -> {root}\n\n"
                f"Resting {self.rest_minutes.get():g} min between files.\n\n"
                "You can close this window — it keeps running, and picks up "
                "where it left off if the machine restarts.\n\nStart now?"):
            return

        # A leftover STOP file would end the run immediately.
        try:
            os.remove(auto.stop_path(root))
        except OSError:
            pass

        exe = sys.executable
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(pyw):
            exe = pyw
        cmd = [exe, os.path.join(_THIS_DIR, "auto_pipeline.py"), folder,
               "--outdir", root,
               "--workers", str(max(1, self.workers.get())),
               "--rest-minutes", str(max(0.0, self.rest_minutes.get()))]
        if not self.queue_extraction.get():
            cmd.append("--no-queue")
        flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
        try:
            subprocess.Popen(cmd, cwd=_THIS_DIR, close_fds=True,
                             creationflags=flags)
        except Exception as e:
            messagebox.showerror("Could not start", str(e))
            return
        self.status_text.set("Running — you can close this window.")

    def _stop(self):
        root = self._output_root()
        if not root:
            return
        os.makedirs(root, exist_ok=True)
        open(auto.stop_path(root), "w").close()
        self.status_text.set("Stop requested — it will finish the current file "
                             "and exit. Press Start to pick up again.")

    def _resume_all(self):
        runs = auto.unfinished_runs()
        if not runs:
            messagebox.showinfo("Nothing to resume",
                                "Every registered run is finished or stopped.")
            return
        n = auto.resume_all(log=lambda m: self.status_text.set(m))
        self.status_text.set(f"Resumed {n} run(s) in the background.")

    def _toggle_autostart(self):
        try:
            if self.autostart_on.get():
                path = autostart.enable(auto.AUTOSTART_TASK, "auto_pipeline.py",
                                        ["--resume-all"])
                messagebox.showinfo(
                    "Restart-proof",
                    "Any run still unfinished will continue automatically the "
                    "next time you log in to Windows.\n\nNothing can run while "
                    f"the PC is off.\n\n{path}")
            else:
                autostart.disable(auto.AUTOSTART_TASK)
        except Exception as e:
            self.autostart_on.set(autostart.enabled(auto.AUTOSTART_TASK))
            messagebox.showerror("Auto-resume", str(e))

    def _open_output(self):
        root = self._output_root()
        if root and os.path.isdir(root):
            os.startfile(root)

    def _open_log(self):
        """The log file is the ground truth — a detached run has no console."""
        root = self._output_root()
        path = auto.log_path(root) if root else ""
        if path and os.path.isfile(path):
            os.startfile(path)
        else:
            messagebox.showinfo("No log yet",
                                "Nothing has been written for this folder yet.\n\n"
                                f"It will appear at:\n{path}")

    # -------------------------------------------------------------- polling
    def _tick(self):
        """Re-read the run's state file — that is the only link to the detached
        process, and it is also what survives closing this window."""
        root = self._output_root()
        state = auto.read_state(root) if root else None

        alive, why = auto.is_running(state)
        if alive:
            self.live_dot.configure(foreground="#1aa021")
            self.live_label.configure(text="RUNNING in the background")
        elif state and state.get("state") == "done":
            self.live_dot.configure(foreground="#1a6fd0")
            self.live_label.configure(text="Finished")
        elif state:
            self.live_dot.configure(foreground="#c07000")
            self.live_label.configure(text="NOT running — press Start to resume")
        else:
            self.live_dot.configure(foreground="#999")
            self.live_label.configure(text="Not started")
        detail = why if state else ""
        if state and state.get("activity") and alive:
            detail = f"{state['activity']}  ·  {why}"
        self.live_detail.configure(text=detail)

        if state:
            self.tree.delete(*self.tree.get_children())
            for entry in state.get("files", []):
                st = entry.get("stats") or {}
                ready = st.get("ready_active", "")
                if ready != "" and st.get("ready_inactive"):
                    ready = st["ready_active"] + st["ready_inactive"]
                self.tree.insert(
                    "", "end",
                    values=(os.path.basename(entry.get("input", "")),
                            entry.get("state", ""), ready,
                            # "Queued" is the normal case now; a run started
                            # with --extract crawled inline and reports that
                            # instead.
                            st.get("extracted") or
                            st.get("queued_for_extraction", ""),
                            st.get("seconds", "")))
            total = state.get("files_total") or 1
            self.progress.configure(maximum=total, value=state.get("files_done", 0))
            run_state = state.get("state", "")
            msg = (f"{run_state} — {state.get('files_done', 0)}/"
                   f"{state.get('files_total', 0)} files")
            if run_state == "resting" and state.get("resume_at"):
                mins = max(0, (state["resume_at"] - time.time()) / 60)
                msg += f", resting {mins:.1f} min (carries on by itself)"
            elif state.get("current"):
                msg += f" — now: {os.path.basename(state['current'])}"
            self.status_text.set(msg)
        self.after(3000, self._tick)


if __name__ == "__main__":
    AutoApp().mainloop()
