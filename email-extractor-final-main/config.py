"""
config.py
Configuration file for Email Discovery Engine
"""

import os
import sys

# ==========================================================
# INPUT / OUTPUT
# ==========================================================

INPUT_FOLDER = "input"

if len(sys.argv) > 1:
    INPUT_FILE = os.path.join(INPUT_FOLDER, sys.argv[1])
else:
    INPUT_FILE = os.path.join(INPUT_FOLDER, "websites.xlsx")

# Import-safe: existence is validated by the standalone processor at run time,
# NOT at import — so this config can be imported as a library (by the verifier
# project's email_scraper adapter) without requiring an input file.

OUTPUT_FOLDER = "output"
LOG_FOLDER = "logs"

os.makedirs(OUTPUT_FOLDER, exist_ok=True)
os.makedirs(LOG_FOLDER, exist_ok=True)

# =====================================
# Pipeline
# =====================================

RESULT_BATCH_SIZE = 100

# ==========================================================
# OUTPUT FILES
# ==========================================================

NO_EMAIL_FILE = os.path.join(OUTPUT_FOLDER, "no_email_websites.xlsx")
DISCOVERED_EMAIL_FILE = os.path.join(OUTPUT_FOLDER, "discovered_emails.xlsx")
FAILED_WEBSITES_FILE = os.path.join(OUTPUT_FOLDER, "failed_websites.xlsx")
LOG_FILE = os.path.join(LOG_FOLDER, "email_discovery.log")

# ==========================================================
# EXCEL COLUMN NAMES
# ==========================================================

DOMAIN_COLUMN = "domain"
URL_COLUMN = "domain_url"
EMAIL_COLUMN = "emails"

# ==========================================================
# WEBSITE SETTINGS
# ==========================================================

CONNECT_TIMEOUT = 2
REQUEST_TIMEOUT = 6
MAX_REDIRECTS = 5
MAX_RETRIES = 1
MAX_WORKERS = 20

# ==========================================================
# CRAWLER SETTINGS
# ==========================================================

# FAST MODE: homepage + contact page, nothing else. Header/footer live in the
# homepage DOM, so they cost no extra request, and the crawl returns the moment
# an address is found. Depth 1 = never follow links beyond the contact page.
CRAWL_DEPTH = 1
MAX_PAGES = 3            # homepage + at most MAX_CONTACT_PAGES
MAX_CONTACT_PAGES = 2    # contact links followed from the homepage
EXTRACT_TIMEOUT = 20
CRAWLER_PAGE_WORKERS = 2  # concurrent downloads within one site

# ==========================================================
# THROTTLE / RATE LIMITING  (see crawler/throttle.py)
# ==========================================================

# What got us "Too Many Requests": 20 workers, no pause, and a list where
# thousands of rows sit on ONE platform (Wix, Square Online, Squarespace).
# Per-host limits do nothing there - every store is a different hostname in
# front of the same edge - so the throttle also groups sites by the platform
# it recognises in the response headers and pauses the whole platform at once.
#
# Every value below can be overridden by an environment variable of the same
# name, so a run can be made gentler without editing this file:
#     set THROTTLE_MAX_RPS=4

THROTTLE_ENABLED = 1

THROTTLE_HOST_MIN_INTERVAL = 1.0    # seconds between requests to one host
THROTTLE_MAX_RPS = 8.0              # ceiling across ALL hosts together
THROTTLE_MAX_WAIT = 300.0           # longer cooldown than this -> defer the site

THROTTLE_HOST_COOLDOWN = 60.0       # first pause for a host that answers 429
THROTTLE_HOST_COOLDOWN_MAX = 900.0  # ...doubling up to this

THROTTLE_PLATFORM_STRIKES = 5       # 429s from one platform before it pauses
THROTTLE_PLATFORM_WINDOW = 120.0    # ...counted over this many seconds
THROTTLE_PLATFORM_COOLDOWN = 300.0  # first pause for that platform
THROTTLE_PLATFORM_COOLDOWN_MAX = 3600.0

THROTTLE_GLOBAL_STRIKES = 25        # 429s from everywhere = the IP is throttled
THROTTLE_GLOBAL_WINDOW = 60.0
THROTTLE_GLOBAL_COOLDOWN = 180.0

# ==========================================================
# USER AGENT
# ==========================================================

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/137.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "text/plain;q=0.8,*/*;q=0.7"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

# ==========================================================
# EMAIL REGEX
# ==========================================================

EMAIL_REGEX = (
    r"[A-Za-z0-9._%+-]+@"
    r"[A-Za-z0-9.-]+\."
    r"[A-Za-z]{2,}"
)

# ==========================================================
# FALLBACKS — run only for a site where the crawl found NO email
# ==========================================================

# NOTE: there is no role-email fallback any more. We used to invent info@,
# sales@, contact@, hello@ and support@ for every site the crawl came up empty
# on. Those addresses were guesses, not discoveries — they inflated every file
# with five unverified rows per domain. A site with no findable email is now
# simply left empty.

# --- Google search fallback (OPT-IN — off by default) ---------------------
# Runs `site:<domain> "@"` and scrapes emails from the results page. This
# violates Google's ToS and gets CAPTCHA/IP-blocked after a few hundred queries,
# so it is UNUSABLE on a 6.5-lakh run. Leave it OFF for bulk; only flip it on
# for a small hand-picked batch (and expect Google to block it quickly). For
# reliable search enrichment use a paid Search API instead.
GOOGLE_FALLBACK = False
GOOGLE_FALLBACK_DELAY = 3.0         # seconds between queries (be gentle)
GOOGLE_FALLBACK_TIMEOUT = 8
GOOGLE_SOURCE = "Google"
