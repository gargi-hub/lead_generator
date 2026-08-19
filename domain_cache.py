#!/usr/bin/env python3
"""
Persistent "already verified" domain cache  (SQLite, standard library only).

WHY THIS EXISTS
---------------
The website check is by far the slowest part of the pipeline (DNS + HTTP per
site). Two things made a 200k-row BuiltWith run take 8-10 hours:

  1. The same domain appears MANY times in one export (one row per email /
     per technology), and every row was checked separately.
  2. Domains already verified in an earlier campaign were checked again from
     scratch on the next upload.

This module fixes (2) — a small SQLite file remembers every domain we have ever
checked and its Active/Dead verdict, so repeat domains are answered from disk
instead of the network. (websitechk.check_rows fixes (1) by checking each
unique domain only once per run.)

The cache lives NEXT TO THE SCRIPTS by default (not in the campaign/Drive
folder) so it is shared by every campaign and never syncs to the cloud.

Usage
-----
    from domain_cache import DomainCache
    cache = DomainCache()                      # default path, shared
    hits = cache.get_many(['abc.com', ...])    # {domain: (status, status_code)}
    cache.put('abc.com', 'Active', 200)
    cache.flush()

Safety valves (a bad run must not poison the cache forever):
    cache.forget_status('Dead')   # re-check every domain we called Dead
    cache.prune(days=90)          # drop entries older than N days
    cache.clear()                 # wipe everything
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time

# Shared cache file, kept beside the scripts (NOT in the output/Drive folder).
DEFAULT_CACHE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "domain_status_cache.sqlite3")

# 0 = entries never expire. Set >0 to force a re-check of anything older.
DEFAULT_MAX_AGE_DAYS = 0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS domains (
    domain      TEXT PRIMARY KEY,
    status      TEXT NOT NULL,
    status_code TEXT,
    checked_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_domains_status ON domains(status);
"""

_SQLITE_VARS = 900          # keep IN (...) clauses under SQLite's limit
_FLUSH_EVERY = 500          # buffered writes before an automatic commit
_FLUSH_RETRIES = 4          # attempts before a batch is given up on
BUSY_TIMEOUT = 120.0        # seconds to wait for another run's write lock


class DomainCache:
    """Thread-safe domain -> (status, status_code) store backed by SQLite."""

    def __init__(self, path: str | None = None):
        self.path = path or DEFAULT_CACHE_PATH
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, str, float]] = {}
        d = os.path.dirname(os.path.abspath(self.path))
        if d:
            os.makedirs(d, exist_ok=True)
        # SQLite allows ONE writer at a time. Several pipeline runs share this
        # one cache file, each with ~20 worker threads committing batches, so
        # waiting for the lock is normal and must not be an error. Python's
        # default timeout is 5s, which is far too short under that load — it
        # raised "database is locked" and killed 27 files mid-run.
        self.conn = sqlite3.connect(self.path, check_same_thread=False,
                                    timeout=BUSY_TIMEOUT)
        with self._lock:
            self.conn.executescript(_SCHEMA)
            # WAL + relaxed sync: this is a rebuildable cache, not ledger data.
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
                self.conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT * 1000)}")
            except sqlite3.DatabaseError:
                pass
            self.conn.commit()

    # ---------------------------------------------------------------- reads --

    def get_many(self, domains, max_age_days: float | None = None) -> dict:
        """{domain: (status, status_code)} for the domains we already know.

        max_age_days=0/None -> entries never expire; >0 -> anything checked
        longer ago than that is treated as unknown (will be re-checked)."""
        wanted = [d for d in dict.fromkeys(domains) if d]
        if not wanted:
            return {}
        cutoff = 0.0
        if max_age_days and max_age_days > 0:
            cutoff = time.time() - float(max_age_days) * 86400.0

        found: dict[str, tuple[str, str]] = {}
        with self._lock:
            for i in range(0, len(wanted), _SQLITE_VARS):
                chunk = wanted[i:i + _SQLITE_VARS]
                q = ("SELECT domain, status, status_code, checked_at FROM domains "
                     f"WHERE domain IN ({','.join('?' * len(chunk))})")
                try:
                    rows = self.conn.execute(q, chunk).fetchall()
                except sqlite3.Error:
                    # Unreadable cache = cache miss, never a failed run. The
                    # worst case is that we check these domains again.
                    continue
                for dom, status, code, checked_at in rows:
                    if cutoff and (checked_at or 0) < cutoff:
                        continue            # stale -> re-check
                    found[dom] = (status, code)
        # Anything written this run but not yet committed still counts as known.
        for dom in wanted:
            if dom not in found and dom in self._pending:
                status, code, _ = self._pending[dom]
                found[dom] = (status, code)
        return found

    def get(self, domain: str, max_age_days: float | None = None):
        return self.get_many([domain], max_age_days).get(domain)

    def count(self) -> int:
        with self._lock:
            (n,) = self.conn.execute("SELECT COUNT(*) FROM domains").fetchone()
        return int(n) + len(self._pending)

    def count_by_status(self) -> dict:
        with self._lock:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) FROM domains GROUP BY status").fetchall()
        return {status: int(n) for status, n in rows}

    # --------------------------------------------------------------- writes --

    def put(self, domain: str, status: str, status_code=None):
        """Remember one verdict. Buffered; committed by flush() or every
        _FLUSH_EVERY writes so a long run keeps its progress if it crashes."""
        if not domain or not status:
            return
        with self._lock:
            self._pending[domain] = (status, "" if status_code is None
                                     else str(status_code), time.time())
            due = len(self._pending) >= _FLUSH_EVERY
        if due:
            self.flush()

    def put_many(self, items):
        for domain, status, code in items:
            self.put(domain, status, code)

    def flush(self, log=None):
        """Commit the buffered verdicts.

        NEVER raises. This is a cache: failing to remember a verdict is a minor
        loss (the domain gets re-checked next time), whereas raising here aborts
        the campaign the caller was half way through. A locked database once
        cost 27 files that way — each had finished cleanup, then died on the
        first cache write of the website check.
        """
        with self._lock:
            if not self._pending:
                return True
            rows = [(d, s, c, t) for d, (s, c, t) in self._pending.items()]
            sql = ("INSERT INTO domains (domain, status, status_code, checked_at) "
                   "VALUES (?, ?, ?, ?) ON CONFLICT(domain) DO UPDATE SET "
                   "status=excluded.status, status_code=excluded.status_code, "
                   "checked_at=excluded.checked_at")
            for attempt in range(_FLUSH_RETRIES):
                try:
                    self.conn.executemany(sql, rows)
                    self.conn.commit()
                    self._pending.clear()
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" not in str(e).lower() and "busy" not in str(e).lower():
                        break
                    try:
                        self.conn.rollback()
                    except sqlite3.Error:
                        pass
                    if attempt < _FLUSH_RETRIES - 1:
                        time.sleep(1.5 * (attempt + 1))   # let the other run finish
                except sqlite3.Error:
                    break

            # Out of retries. Drop the batch rather than growing it forever;
            # these domains simply get checked again on a later run.
            lost = len(self._pending)
            self._pending.clear()
            if log:
                log(f"  (cache busy - {lost} verdict(s) not saved; they will be "
                    f"re-checked next run. The run itself is unaffected.)")
            return False

    # ------------------------------------------------------------ safety net --

    def forget_status(self, status: str) -> int:
        """Drop every entry with this verdict (e.g. 'Dead') so it is re-checked.
        Use after a run you do not trust."""
        self.flush()
        with self._lock:
            cur = self.conn.execute("DELETE FROM domains WHERE status = ?",
                                    (status,))
            n = cur.rowcount
            self.conn.commit()
        return max(0, n)

    def find_outages(self, hours: float = 48, min_dead_pct: float = 60.0,
                     min_rows: int = 30) -> list:
        """Minutes that look like OUR internet was down, not the sites.

        A normal minute is ~5-12% Dead. A minute that is almost entirely Dead
        means the checker could not reach anything — every verdict written then
        is worthless. Returns [(minute, active, dead)] worst first.
        """
        cutoff = time.time() - hours * 3600
        q = ("SELECT strftime('%Y-%m-%d %H:%M', checked_at, 'unixepoch', "
             "'localtime') AS m, "
             "SUM(status='Active'), SUM(status='Dead'), COUNT(*) "
             "FROM domains WHERE checked_at > ? GROUP BY m HAVING COUNT(*) >= ? "
             "AND (SUM(status='Dead') * 100.0 / COUNT(*)) >= ? ORDER BY m")
        with self._lock:
            rows = self.conn.execute(q, (cutoff, min_rows, min_dead_pct)).fetchall()
        return [(m, int(a or 0), int(d or 0)) for m, a, d, _n in rows]

    def forget_window(self, start_ts: float, end_ts: float,
                      status: str = "Dead") -> int:
        """Drop verdicts recorded between two timestamps so they are checked
        again. Used to undo an outage: the sites were never really unreachable,
        our connection was."""
        with self._lock:
            self._pending.clear()          # don't re-write what we just deleted
            cur = self.conn.execute(
                "DELETE FROM domains WHERE checked_at BETWEEN ? AND ?"
                + (" AND status = ?" if status else ""),
                (start_ts, end_ts) + ((status,) if status else ()))
            self.conn.commit()
            return cur.rowcount

    def prune(self, days: float) -> int:
        """Drop entries older than `days`."""
        self.flush()
        cutoff = time.time() - float(days) * 86400.0
        with self._lock:
            cur = self.conn.execute("DELETE FROM domains WHERE checked_at < ?",
                                    (cutoff,))
            n = cur.rowcount
            self.conn.commit()
        return max(0, n)

    def clear(self) -> int:
        with self._lock:
            self._pending.clear()
            (n,) = self.conn.execute("SELECT COUNT(*) FROM domains").fetchone()
            self.conn.execute("DELETE FROM domains")
            self.conn.commit()
        return int(n)

    def close(self):
        try:
            self.flush()
        finally:
            with self._lock:
                self.conn.close()

    # ------------------------------------------------------------------------ #

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="Inspect / maintain the verified-domain cache.")
    ap.add_argument("--path", default=DEFAULT_CACHE_PATH)
    ap.add_argument("--stats", action="store_true", help="show what is cached")
    ap.add_argument("--forget", metavar="STATUS",
                    help="delete all entries with this status (Active / Dead)")
    ap.add_argument("--prune", type=float, metavar="DAYS",
                    help="delete entries older than DAYS")
    ap.add_argument("--clear", action="store_true", help="wipe the whole cache")
    ap.add_argument("--find-outages", nargs="?", type=float, const=48,
                    metavar="HOURS",
                    help="list minutes where OUR connection was clearly down "
                         "(almost everything marked Dead) in the last HOURS.")
    ap.add_argument("--repair-outages", nargs="?", type=float, const=48,
                    metavar="HOURS",
                    help="delete the Dead verdicts recorded during those "
                         "outages so the sites get a fair re-check.")
    a = ap.parse_args()

    c = DomainCache(a.path)

    if a.find_outages or a.repair_outages:
        hours = a.repair_outages or a.find_outages
        bad = c.find_outages(hours)
        if not bad:
            print(f"No outage-looking minutes in the last {hours:g}h.")
        else:
            total = sum(d for _m, _a, d in bad)
            print(f"{len(bad)} suspicious minute(s) in the last {hours:g}h, "
                  f"{total:,} Dead verdicts recorded while offline:")
            for m, act, dead in bad:
                print(f"   {m}   active={act:<5} dead={dead}")
            if a.repair_outages:
                import datetime as _dt
                removed = 0
                for m, _act, _dead in bad:
                    t0 = _dt.datetime.strptime(m, "%Y-%m-%d %H:%M").timestamp()
                    removed += c.forget_window(t0, t0 + 60, "Dead")
                print(f"\nRemoved {removed:,} false Dead verdicts — those "
                      f"domains will be checked again on the next run.")

    if a.clear:
        print(f"Cleared {c.clear()} domains.")
    if a.forget:
        print(f"Forgot {c.forget_status(a.forget)} '{a.forget}' domains.")
    if a.prune:
        print(f"Pruned {c.prune(a.prune)} domains older than {a.prune} days.")
    print(f"Cache file : {c.path}")
    print(f"Domains    : {c.count()}")
    for status, n in sorted(c.count_by_status().items()):
        print(f"  {status:<10}: {n}")
    c.close()
