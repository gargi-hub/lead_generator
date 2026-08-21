#!/usr/bin/env python3
"""
Adapter that lets the verifier GUI reuse the crawler in ../email_extractor to
find emails for records that have none.

We bypass that project's Excel/CLI plumbing (processor.py, pipeline.py,
result_writer.py) and drive its Worker directly:

    Worker().process(url)  ->  WebsiteTask(.emails, .status)

Fast crawl: homepage, then its contact page, and stop. Header and footer are
part of the homepage DOM, so they cost no extra request, and a homepage that
yields an address ends the crawl right there — most sites are ONE download.
about / team / careers / legal pages are not visited; if the address is not on
the homepage or the contact page, the site is left empty.

Nothing here imports the heavy crawler at module load; the Worker is built lazily
on first use so this module is safe to import even if email_extractor is absent.
"""

from __future__ import annotations

import os
import sys
import threading
import warnings

# The deep engine crawls sitemap.xml/robots.txt and parses them with lxml, which
# triggers noisy bs4 warnings. Silence them so logs/console stay readable.
try:
    from bs4 import XMLParsedAsHTMLWarning
    warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
except Exception:
    pass

# Locate the email-extraction engine. Default = the deep engine bundled inside
# this project (email-extractor-final-main). Override with EMAIL_EXTRACTOR_DIR.
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
EMAIL_EXTRACTOR_DIR = os.environ.get(
    "EMAIL_EXTRACTOR_DIR",
    os.path.join(_THIS_DIR, "email-extractor-final-main"),
)

_worker = None
_worker_pages = None
_lock = threading.Lock()


def available() -> bool:
    """True if the email-extraction engine can be found on disk."""
    return os.path.isdir(EMAIL_EXTRACTOR_DIR) and os.path.isfile(
        os.path.join(EMAIL_EXTRACTOR_DIR, "config.py"))


def _ensure_worker(max_pages: int):
    """Lazily import the deep crawler and build one shared Worker.

    The engine's crawler.py binds MAX_PAGES from config at import time, so we
    set it on both `config` and the already-imported `crawler.crawler` module.
    crawl() reads the module global at call time, so patching it also updates
    the page cap on later calls without rebuilding the Worker.
    """
    global _worker, _worker_pages
    with _lock:
        if not available():
            raise FileNotFoundError(
                f"Email-extraction engine not found at {EMAIL_EXTRACTOR_DIR}. "
                f"Set the EMAIL_EXTRACTOR_DIR environment variable to its path.")
        if EMAIL_EXTRACTOR_DIR not in sys.path:
            sys.path.insert(0, EMAIL_EXTRACTOR_DIR)

        import config                       # import-safe (no file needed)
        config.MAX_PAGES = int(max_pages)
        try:
            import crawler.crawler as _cc    # patch the page cap actually used
            _cc.MAX_PAGES = int(max_pages)
        except Exception:
            pass

        if _worker is None:
            from engine.worker import Worker
            _worker = Worker()
        _worker_pages = int(max_pages)
        return _worker


# Crawl statuses that mean "come back later", not "this site has no email".
# A site that ends on one of these must NOT be checkpointed as done.
RATE_LIMITED_STATUS = "RATE_LIMITED"


def set_options(*, google_fallback=None, host_interval=None, max_rps=None,
                max_wait=None, throttle=None):
    """Toggle the engine's behaviour at runtime (before crawling).

    Safe to call repeatedly; only the arguments you pass are changed. Reads the
    same `config` module the crawler uses, so the flag takes effect on the next
    site processed.

    google_fallback — Google search is the only fallback left; the role-email
        fallback (info@, sales@, contact@ … invented for every empty site) has
        been removed.
    host_interval / max_rps / max_wait / throttle — the politeness brakes, see
        crawler/throttle.py. These are how the extractor runs gentler than the
        old 20-workers-flat-out crawl that got the IP rate-limited.
    """
    if EMAIL_EXTRACTOR_DIR not in sys.path:
        sys.path.insert(0, EMAIL_EXTRACTOR_DIR)
    try:
        import config
    except Exception:
        return
    if google_fallback is not None:
        config.GOOGLE_FALLBACK = bool(google_fallback)

    th = _throttle()
    if th is not None:
        th.configure(ENABLED=None if throttle is None else bool(throttle),
                     HOST_MIN_INTERVAL=host_interval, MAX_RPS=max_rps,
                     MAX_WAIT=max_wait)


def _throttle():
    """The engine's throttle module, or None if the engine is not installed."""
    if not available():
        return None
    if EMAIL_EXTRACTOR_DIR not in sys.path:
        sys.path.insert(0, EMAIL_EXTRACTOR_DIR)
    try:
        from crawler import throttle
        return throttle
    except Exception:
        return None


def set_throttle_hooks(*, stop_check=None, logger=None):
    """Let the caller stop a cooldown early, and see the pause notices.

    Without the logger a platform-wide pause is invisible — the run just looks
    slow. With it, the extraction log says "rate limited by wix — pausing every
    wix site for 5 min", which is the one thing worth knowing.
    """
    th = _throttle()
    if th is None:
        return
    if stop_check is not None:
        th.set_stop_check(stop_check)
    if logger is not None:
        th.set_logger(logger)


def throttle_snapshot() -> dict:
    """Counters and current pauses, for logs and status files. {} if absent."""
    th = _throttle()
    return th.snapshot() if th is not None else {}


def throttle_reset():
    """Forget every strike and cooldown — used between separate runs."""
    th = _throttle()
    if th is not None:
        th.reset()


def is_rate_limited(status) -> bool:
    """True when scrape_one's status means 'too many requests, retry later'."""
    return str(status or "").upper().startswith(RATE_LIMITED_STATUS)


def normalize_url(url) -> str | None:
    """Bare domains -> https://… ; strip stray leading slashes. None if empty."""
    u = str(url or "").strip()
    if not u:
        return None
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u.lstrip("/")
    return u


def _domain_of(u) -> str:
    """Bare registrable-ish domain for an URL/host (lowercased, no www/port)."""
    from urllib.parse import urlparse
    net = urlparse(str(u)).netloc if "://" in str(u) else str(u)
    net = net.lower().split("/")[0].split(":")[0]
    if net.startswith("www."):
        net = net[4:]
    return net


def _rank_emails(task) -> list:
    """Return the task's emails cleaned, deduped and BEST-FIRST.

    Each address is first repaired (trailing junk glued onto the TLD is cut,
    e.g. "gmail.comwhatsapp" -> "gmail.com") so the top-N cap keeps 5 clean,
    distinct emails. Ranking: highest confidence first, then on-domain before
    off-domain, then alpha. Every address here was really found on the site.
    """
    domain = _domain_of(task.final_url or task.url)
    confs = getattr(task, "email_confidences", {}) or {}
    try:
        from email_verifier import repair_email
    except Exception:
        def repair_email(e):
            return e

    # Repair, then keep the highest confidence seen per cleaned address.
    best_conf: dict[str, int] = {}
    for e in task.emails:
        conf = int(confs.get(e, confs.get(e.lower(), 0)) or 0)
        clean = repair_email(e.lower())
        if clean not in best_conf or conf > best_conf[clean]:
            best_conf[clean] = conf

    def keyf(email):
        on_domain = bool(domain) and email.endswith("@" + domain)
        return (-best_conf[email], 0 if on_domain else 1, email)

    return sorted(best_conf, key=keyf)


def scrape_one(url, max_pages: int = 3):
    """Crawl one site for emails: homepage, then its contact page, stop.

    `max_pages` is a hard cap on downloads per site (default 3 = homepage +
    2 contact pages). The crawl returns as soon as an address is found.

    Returns (status, [emails]) where status is the crawler's task status
    (EMAIL_FOUND / NO_EMAIL_FOUND / CONTACT_FORM_ONLY / DEAD_SITE /
    RATE_LIMITED / ...), or an error marker. Emails are returned BEST-FIRST
    (see _rank_emails); [] if none.

    RATE_LIMITED is the one status a caller must not treat as an answer: the
    site was never really read, so it belongs in a retry round rather than in
    the output as a store with no address.
    """
    norm = normalize_url(url)
    if not norm:
        return "EMPTY_URL", []
    try:
        worker = _ensure_worker(max_pages)
        task = worker.process(norm)
    except Exception as e:  # never let one bad site kill the batch
        return f"ERROR:{type(e).__name__}", []
    return task.status, _rank_emails(task)


if __name__ == "__main__":
    # Quick manual test:  python email_scraper.py example.com [more.com ...]
    for arg in (sys.argv[1:] or ["example.com"]):
        st, ems = scrape_one(arg, max_pages=3)
        print(f"{arg:40}  {st:18}  {ems}")
