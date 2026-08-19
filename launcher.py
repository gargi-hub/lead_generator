#!/usr/bin/env python3
"""
Pipeline Launcher — the friendly front door to the whole toolkit.

One window with a button for each step of the workflow. Click a step and its
tool opens in its own window (they run independently, so you can have several
open at once).

  Step 1  Verify         websitechk + email pre-filter        -> verifier_gui.py
  Extra   Find emails    crawl sites that had no email         -> email_extractor_gui.py
  Step 2  AI enrichment  add ai_* personalization columns      -> ai_enrich_gui.py

Run:  python launcher.py     (or double-click  Start Here.bat)
"""

from __future__ import annotations

import os
import subprocess
import sys

import tkinter as tk
from tkinter import ttk, messagebox

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(_THIS_DIR, ".env")
PLACEHOLDER_KEY = "sk-your-openai-key-here"

MUTED = "#666"
OK_GREEN, WARN_RED = "#127a29", "#a00"
ACCENT = "#1a4d8f"

# Each step: (badge, title, description, script, needs_key)
STEPS = [
    ("A", "Unattended — process a whole folder by itself",
     "Point it at a folder of CSVs and walk away. Every file goes through "
     "cleanup, the website check, the email pre-filter and the email crawl on "
     "its own, one after another, with a rest in between. It resumes by itself "
     "after a restart. No buttons to press once it starts.",
     "auto_pipeline_gui.py", False),
    ("1", "Verify websites & emails",
     "Clean the input CSV, check which sites are live, and pre-filter emails "
     "(syntax / disposable / duplicates) so only good rows go to the paid tool.",
     "verifier_gui.py", False),
    ("+", "Find missing emails (extractor)",
     "Optional. Crawl the websites of rows that had no email and fill in any "
     "address found. Runs independently of the main pipeline.",
     "email_extractor_gui.py", False),
    ("+", "Filter records with a mobile app",
     "Scan a folder (and all subfolders) of CSV and Excel files — even hundreds "
     "of big files — and pull records that have an Android or iOS app id. Choose "
     "the final list (website, app id, email — one row per unique email) or keep "
     "all columns. Runs independently of the main pipeline.",
     "app_filter_gui.py", False),
    ("2", "AI enrichment",
     "Add AI personalization columns (subject lines, opening line, industry, "
     "platform, suggested services…) to your final Reoon data — CSV or Google Sheet.",
     "ai_enrich_gui.py", True),
    ("+", "Split by category / industry",
     "Take processed leads and write one file per category — Vertical, "
     "categories or ai_industry, whichever your data has. Runs on a campaign "
     "folder or any folder of CSVs.",
     "split_by_category_gui.py", False),
]


def _key_is_set() -> bool:
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_PATH, override=True)
    except Exception:
        pass
    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    return bool(key) and key != PLACEHOLDER_KEY


def _pythonw() -> str:
    """Prefer pythonw.exe so launched GUIs have no stray console window."""
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return pyw if os.path.isfile(pyw) else exe


class Launcher(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Lead Pipeline — Launcher")
        self.geometry("720x620")
        self.minsize(660, 560)

        self._build_ui()

    def _build_ui(self):
        ttk.Label(self, text="Lead Pipeline", font=("Segoe UI", 20, "bold"),
                  foreground=ACCENT).pack(anchor="w", padx=22, pady=(18, 0))
        ttk.Label(self, text="Pick a step. Each tool opens in its own window — work "
                             "through them top to bottom.", foreground=MUTED,
                  wraplength=660, justify="left").pack(anchor="w", padx=22, pady=(2, 12))

        for badge, title, desc, script, needs_key in STEPS:
            self._step_card(badge, title, desc, script, needs_key)

        # ---- footer: API key status ------------------------------------- #
        ttk.Separator(self).pack(fill="x", padx=22, pady=(8, 6))
        foot = ttk.Frame(self)
        foot.pack(fill="x", padx=22, pady=(0, 14))
        self.key_label = ttk.Label(foot, text="")
        self.key_label.pack(side="left")
        ttk.Button(foot, text="Open .env", command=self._open_env).pack(side="right")
        ttk.Button(foot, text="Re-check key", command=self._refresh_key).pack(
            side="right", padx=6)
        self._refresh_key()

    def _step_card(self, badge, title, desc, script, needs_key):
        card = ttk.LabelFrame(self, text=f"  Step {badge}  " if badge.isdigit()
                              else "  Optional  ")
        card.pack(fill="x", padx=22, pady=6)
        inner = ttk.Frame(card)
        inner.pack(fill="x", padx=10, pady=8)
        inner.columnconfigure(0, weight=1)

        ttk.Label(inner, text=title, font=("Segoe UI", 12, "bold")).grid(
            row=0, column=0, sticky="w")
        ttk.Label(inner, text=desc, foreground=MUTED, wraplength=520,
                  justify="left").grid(row=1, column=0, sticky="w", pady=(2, 0))
        btn = ttk.Button(inner, text="Open  ▶",
                         command=lambda s=script: self._launch(s))
        btn.grid(row=0, column=1, rowspan=2, padx=(12, 2), sticky="e")

    def _launch(self, script):
        path = os.path.join(_THIS_DIR, script)
        if not os.path.isfile(path):
            messagebox.showerror("Not found", f"Could not find:\n{path}")
            return
        try:
            subprocess.Popen([_pythonw(), path], cwd=_THIS_DIR)
        except Exception as e:
            messagebox.showerror("Launch failed", str(e))

    def _refresh_key(self):
        if _key_is_set():
            self.key_label.configure(text="✓  OpenAI key detected (needed for Step 2)",
                                     foreground=OK_GREEN)
        else:
            self.key_label.configure(
                text="✗  No OpenAI key yet — click 'Open .env' and paste it before Step 2.",
                foreground=WARN_RED)

    def _open_env(self):
        if not os.path.isfile(ENV_PATH):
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
            os.startfile(ENV_PATH)
        except Exception:
            messagebox.showinfo("Open .env", f"Edit this file and paste your key:\n\n"
                                              f"{ENV_PATH}")


def main():
    Launcher().mainloop()


if __name__ == "__main__":
    main()
