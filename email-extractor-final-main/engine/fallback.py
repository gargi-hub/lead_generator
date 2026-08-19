"""
fallback.py

Recovery step for a site whose crawl found NO email.

Only one is left: the Google search fallback (opt-in, config.GOOGLE_FALLBACK) —
scrape `site:<domain> "@"`. Fragile and against Google's ToS, so it is off by
default and only sane for small hand-picked batches.

The role-email fallback that used to live here is GONE. It synthesised info@,
contact@, hello@, sales@ and support@ for every site the crawl came up empty on;
those were guesses, not discoveries, and they filled the output with five
unverified addresses per domain. No email found now means no email written.

Config is read DYNAMICALLY (via the `config` module), so a caller can flip
config.GOOGLE_FALLBACK at runtime — e.g. from the GUI checkbox — and this module
honours it on the next call.
"""

from __future__ import annotations

import re
import time
from urllib.parse import quote_plus

import config
from extractor.validators import is_valid_email

_EMAIL_RE = re.compile(config.EMAIL_REGEX)


def clean_domain(netloc_or_domain: str) -> str:
    """Lower-case, drop a leading 'www.' and any port. Safe (not lstrip-based)."""
    d = (netloc_or_domain or "").strip().lower()
    d = d.split("@")[-1]          # in case a full email slipped in
    d = d.split("/")[0]           # in case a full URL slipped in
    d = d.split(":")[0]           # drop :port
    if d.startswith("www."):
        d = d[4:]
    return d


# --------------------------------------------------------------------------- #
#  Google search fallback (opt-in)
# --------------------------------------------------------------------------- #
def google_email_fallback(task, base_domain: str, log=print) -> int:
    """Scrape `site:<domain> "@"` from Google and add any on-domain emails.

    OFF unless config.GOOGLE_FALLBACK is True. Best-effort: returns 0 (and logs)
    whenever Google blocks the request, which it will do quickly at scale.
    """
    if not getattr(config, "GOOGLE_FALLBACK", False):
        return 0
    domain = clean_domain(base_domain)
    if not domain:
        return 0

    import requests
    query = quote_plus(f'site:{domain} "@"')
    url = f"https://www.google.com/search?q={query}&num=20"
    try:
        time.sleep(config.GOOGLE_FALLBACK_DELAY)   # be gentle / avoid hammering
        resp = requests.get(url, headers=config.HEADERS,
                            timeout=config.GOOGLE_FALLBACK_TIMEOUT)
    except Exception as e:
        log(f"[GOOGLE] {domain}: request failed ({type(e).__name__}).")
        return 0

    if resp.status_code != 200 or "captcha" in resp.text.lower() \
            or "unusual traffic" in resp.text.lower():
        log(f"[GOOGLE] {domain}: blocked/non-200 (status {resp.status_code}).")
        return 0

    added = 0
    for match in set(_EMAIL_RE.findall(resp.text)):
        email = match.lower().strip()
        if not email.endswith("@" + domain) and not email.endswith("." + domain):
            continue
        if not is_valid_email(email):
            continue
        before = len(task.emails)
        task.add_email(email, config.GOOGLE_SOURCE, 70, url)
        if len(task.emails) > before:
            added += 1
    if added:
        log(f"[GOOGLE] {domain}: added {added} email(s) from search results.")
    return added


# --------------------------------------------------------------------------- #
#  Orchestrator
# --------------------------------------------------------------------------- #
def apply_fallbacks(task, base_domain: str, log=print) -> int:
    """Run the enabled fallbacks for a site with no crawled email.

    Google only, and only if it is switched on. A site the crawl left empty
    stays empty otherwise — nothing is invented.
    """
    if task.emails:                    # crawl already found something
        return 0
    return google_email_fallback(task, base_domain, log=log)
